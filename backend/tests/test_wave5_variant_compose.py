"""Wave 5B regressions for verified SQL variant composition."""

from copy import deepcopy

import pytest
from test_migration_mappings import definition
from test_sql_variant_integration import (
    CRV_DOCUMENT,
    CRV_ROWS,
    FIELD_LABELS,
    claim,
    freeze_claim,
    pinned,
)
from test_verified_variant_evidence import receipt, verified

from semantica_agent.modules.distillation.evidence_identity import (
    evidence_fingerprint,
    semantic_fingerprint,
)
from semantica_agent.modules.distillation.evidence_ledger import Evidence
from semantica_agent.modules.distillation.native_plan import NativePlan
from semantica_agent.modules.distillation.sql_variant_admission import PinnedZoneBCatalog
from semantica_agent.modules.distillation.sql_variant_plan import document_variants
from semantica_agent.modules.distillation.topic_evidence import SourceSpan
from semantica_agent.modules.semantics.native import validate_tree

TABLE = "hive.demo.events"
OTHER_TABLE = "hive.demo.other"
FORMULA = "SUM(Amount)"
TARGET = "事件金额"


def _verified(kind, assertion, line, *, raw=None, items=None, **changes):
    target = changes.pop("target", TARGET)
    obj = changes.pop("object", target)
    result = verified(kind, assertion, line, raw=raw, items=items, target=target, **changes)
    result.statement = result.statement.model_copy(update={"object": obj, **changes})
    result.sources[0].rules[0]["fingerprint"] = semantic_fingerprint(result.statement)
    return result


def _with_linked(peer, *candidates):
    peer.sources[0].rules[0]["mention_ids"] = ["m1"]
    peer.sources[0].mentions = [
        dict(mention_id="m1", physical_candidates=list(candidates))
    ]
    return peer


def _catalog():
    return PinnedZoneBCatalog.from_tables(
        [
            dict(
                table_fqn=TABLE,
                columns=["Amount", "EventID", "Category"],
                grain_candidates=["EventID"],
                partition_columns=[],
            )
        ],
        b_snapshot_ref="wave5",
    )


def _item(**values):
    item = dict(receipt(formula=FORMULA, formula_span=FORMULA))
    item.update(values)
    return item


def _structured_document():
    return "\n".join(
        [
            FORMULA,
            "## 聚合",
            "- 聚合: `SUM(...)`",
            "## 涉及表",
            f"- `{TABLE}`",
            "## 物理粒度",
            "- EventID",
        ]
    )


def _structured_claims(*, method="SUM", formula=FORMULA, document=None, with_grain=True):
    document = document or _structured_document()
    receipt_fields = dict(source_tables=[TABLE])
    if with_grain:
        receipt_fields["grain_columns"] = ["EventID"]
    item = dict(receipt(formula=formula, **receipt_fields))
    item["formula"] = formula
    item["formula_span"] = formula
    parent = _verified(
        "formula",
        formula,
        1,
        raw=document,
        items=[item],
        formula=formula,
        target=TARGET,
    )
    shorthand_text = f"- 聚合: `{method}(...)`"
    shorthand = _verified("definition", shorthand_text, 3, raw=shorthand_text, unit="不适用")
    return [parent, shorthand], document


@pytest.mark.parametrize("pending", [False, True])
def test_structured_shorthand_executable_pending_and_native_replay(pending):
    claims, document = _structured_claims(with_grain=not pending)
    candidates, ambiguous = document_variants(claims, document, {}, {})
    assert not ambiguous and len(candidates) == 1
    assert candidates[0].metadata == [claims[1]]

    plan1 = NativePlan(
        {}, claims, True, zone_b_catalog=_catalog(), document_texts={("a", "v1"): document}
    )
    assert plan1.build(), plan1.review_blockers
    assert claims[0].ref == claims[1].ref
    assert claims[0].destination == claims[1].destination
    assert claims[0].destination == ("pending_metrics" if pending else "metric")
    assert not any("AGGREGATE_OWNER_UNPROVEN" in str(b) for b in plan1.review_blockers)

    replay_claims = deepcopy(claims)
    plan2 = NativePlan(
        deepcopy(plan1.docs),
        replay_claims,
        True,
        zone_b_catalog=_catalog(),
        document_texts={("a", "v1"): document},
    )
    assert plan2.build() == [], plan2.review_blockers
    assert replay_claims[0].ref == replay_claims[1].ref == claims[0].ref
    assert replay_claims[0].destination == replay_claims[1].destination == "reuse"


def test_equivalent_wrappers_attach_once_and_mixed_conflicts_do_not_attach():
    document = "\n".join(
        [
            FORMULA,
            f"{TARGET} = {FORMULA}",
            "## 聚合",
            "- 聚合: `SUM(...)`",
            "## 涉及表",
            f"- `{TABLE}`",
            "## 物理粒度",
            "- EventID",
        ]
    )
    item = _item(source_tables=[TABLE], grain_columns=["EventID"])
    parent = _verified("formula", FORMULA, 1, raw=document, items=[item], formula=FORMULA)
    wrapper = _verified(
        "formula",
        f"{TARGET} = {FORMULA}",
        2,
        raw=f"{TARGET} = {FORMULA}",
        items=[_item()],
        formula=f"{TARGET} = {FORMULA}",
    )
    shorthand = _verified("definition", "- 聚合: `SUM(...)`", 4, raw="- 聚合: `SUM(...)`")
    candidates, ambiguous = document_variants([parent, wrapper, shorthand], document, {}, {})
    assert not ambiguous and len(candidates) == 1
    assert candidates[0].metadata == [shorthand]

    # Mixed structured + legacy formulas in a physical document mark owners ambiguous:
    # shorthand must never attach to an ambiguous owner.
    legacy = claim(text=FORMULA, target=TARGET)
    mixed_candidates, _ = document_variants([parent, shorthand, legacy], document, {}, {})
    assert len(mixed_candidates) == 2
    assert all(c.ambiguous for c in mixed_candidates)
    assert all(not c.metadata for c in mixed_candidates)


@pytest.mark.parametrize("legacy_first", [False, True])
def test_mixed_rejected_structured_and_legacy_equivalent_is_order_independent(legacy_first):
    document = "\n".join(
        [
            FORMULA,
            "## 聚合",
            "- 聚合: `SUM(...)`",
        ]
    )
    # Invalid structured receipt (wrong formula_span not in excerpt) is rejected.
    bad_item = dict(receipt(formula=FORMULA, formula_span="MISSING_SPAN"))
    rejected_structured = _verified(
        "formula", FORMULA, 1, raw=FORMULA, items=[bad_item], formula=FORMULA
    )
    valid_legacy = claim(text=FORMULA, target=TARGET)
    valid_legacy.statement = valid_legacy.statement.model_copy(update={"object": TARGET})
    shorthand = _verified("definition", "- 聚合: `SUM(...)`", 3, raw="- 聚合: `SUM(...)`")
    ordered = (
        [valid_legacy, rejected_structured, shorthand]
        if legacy_first
        else [rejected_structured, valid_legacy, shorthand]
    )
    rejected = []
    candidates, _ = document_variants(ordered, document, {}, {}, rejected=rejected)
    assert rejected_structured in rejected
    assert len(candidates) == 1
    assert candidates[0].metadata == []

    plan = NativePlan(
        {}, ordered, True, zone_b_catalog=_catalog(), document_texts={("a", "v1"): document}
    )
    assert plan.build() == []
    assert shorthand.destination == "review_blocker"
    assert shorthand.blocker_code == "AGGREGATE_OWNER_UNPROVEN"


def test_competing_valid_owners_methods_scope_and_conditions_do_not_attach():
    document = "\n".join(
        [
            FORMULA,
            "## 聚合",
            "- 聚合: `SUM(...)`",
            "## 涉及表",
            f"- `{TABLE}`",
            "## 物理粒度",
            "- EventID",
            "SUM(Category)",
        ]
    )
    parent = _verified(
        "formula",
        FORMULA,
        1,
        raw=document,
        items=[_item(source_tables=[TABLE], grain_columns=["EventID"])],
        formula=FORMULA,
    )
    wrong_method = _verified(
        "definition", "- 聚合: `AVG(...)`", 3, raw="- 聚合: `AVG(...)`", unit="不适用"
    )
    wrong_scope = _verified(
        "definition",
        "- 聚合: `SUM(...)`",
        3,
        raw="- 聚合: `SUM(...)`",
        unit="不适用",
        applicable_scope="华东",
    )
    extra = _verified(
        "definition",
        "- 聚合: `SUM(...)`",
        3,
        raw="- 聚合: `SUM(...)`",
        unit="不适用",
        conditions=["仅有效"],
    )
    for metadata in (wrong_method, wrong_scope, extra):
        candidates, _ = document_variants([parent, metadata], document, {}, {})
        assert len(candidates) == 1 and not candidates[0].metadata

    # Two independently frozen, non-rejected competing formulas for the same target/domain/scope.
    second = _verified(
        "formula",
        "SUM(Category)",
        8,
        raw="SUM(Category)",
        items=[],
        formula="SUM(Category)",
    )
    shorthand = _verified("definition", "- 聚合: `SUM(...)`", 3, raw="- 聚合: `SUM(...)`")
    rejected = []
    candidates, _ = document_variants(
        [parent, second, shorthand], document, {}, {}, rejected=rejected
    )
    assert rejected == [] and len(candidates) == 2
    assert all(not c.metadata for c in candidates)


def test_field_rows_join_one_candidate_and_preserve_original_anchors():
    document = "\n".join(
        [
            FORMULA,
            "## 涉及字段",
            "| 字段 | 来源表 | 用途 |",
            "| --- | --- | --- |",
            f"| Amount | {TABLE} | — |",
            f"| Category | {TABLE} | — |",
            "## 涉及表",
            f"- `{TABLE}`",
            "## 物理粒度",
            "- EventID",
        ]
    )
    formula = _verified("formula", FORMULA, 1, raw=FORMULA, items=[])
    l27 = _verified(
        "definition",
        f"| Amount | {TABLE} | — |",
        5,
        raw=f"| Amount | {TABLE} | — |",
        object="Amount",
    )
    l28 = _verified(
        "definition",
        f"| Category | {TABLE} | — |",
        6,
        raw=f"| Category | {TABLE} | — |",
        object="Category",
    )
    l31 = _verified("definition", f"- `{TABLE}`", 8, raw=f"- `{TABLE}`", object="来源表")
    grain = _verified("definition", "- EventID", 10, raw="- EventID", grain="EventID")
    candidates, ambiguous = document_variants([formula, l27, l28, l31, grain], document, {}, {})
    assert not ambiguous and len(candidates) == 1
    candidate = candidates[0]
    assert candidate.evidence.source_tables == [TABLE]
    assert l27 in candidate.peers and l28 in candidate.peers and l31 in candidate.peers
    assert {span.start_line for peer in (l27, l28) for span in peer.spans()} == {5, 6}


def test_verified_field_rows_supply_table_without_l31_but_raw_markdown_cannot():
    base = "\n".join(
        [
            FORMULA,
            "## 涉及字段",
            "",
            "| 字段 | 来源表 | 用途 |",
            "| --- | --- | --- |",
            f"| Amount | {TABLE} | — |",
            "## 物理粒度",
            "- EventID",
        ]
    )
    formula = _verified("formula", FORMULA, 1, raw=FORMULA, items=[])
    field = _verified(
        "definition",
        f"| Amount | {TABLE} | — |",
        6,
        raw=f"| Amount | {TABLE} | — |",
        object="Amount",
    )
    candidates, _ = document_variants([formula, field], base, {}, {})
    assert len(candidates) == 1 and candidates[0].evidence.source_tables == [TABLE]

    # Removing the verified field claim prevents raw Markdown from supplying the table,
    # even when the formula carries an empty structured receipt and a linked table mention.
    formula_with_linked = _with_linked(
        _verified("formula", FORMULA, 1, raw=base, items=[]),
        dict(proposed_table_ref=TABLE),
    )
    candidates, _ = document_variants([formula_with_linked], base, {}, {})
    assert len(candidates) == 1 and candidates[0].evidence.source_tables == []


def test_receipt_cannot_corroborate_table_from_unrelated_field_row():
    document = "\n".join(
        [
            FORMULA,
            "## 涉及字段",
            "| 字段 | 来源表 | 用途 |",
            "| --- | --- | --- |",
            f"| Amount | {OTHER_TABLE} | — |",
            f"| Category | {TABLE} | — |",
            "## 物理粒度",
            "- EventID",
        ]
    )
    bad_receipt = _item(source_tables=[TABLE], grain_columns=["EventID"])
    parent = _verified("formula", FORMULA, 1, raw=document, items=[bad_receipt])
    candidates, _ = document_variants([parent], document, {}, {})
    assert candidates == []
    plan = NativePlan(
        {}, [parent], True, zone_b_catalog=_catalog(), document_texts={("a", "v1"): document}
    )
    assert plan.build() == [] and not plan.docs

    # Competing sources for the same formula operand must block regardless of receipt choice.
    conflict_doc = "\n".join(
        [
            FORMULA,
            "## 涉及字段",
            "| 字段 | 来源表 | 用途 |",
            "| --- | --- | --- |",
            f"| Amount | {TABLE} | — |",
            f"| Amount | {OTHER_TABLE} | — |",
            "## 物理粒度",
            "- EventID",
        ]
    )
    dual_catalog = PinnedZoneBCatalog.from_tables(
        [
            dict(table_fqn=TABLE, columns=["Amount", "EventID"], grain_candidates=["EventID"]),
            dict(
                table_fqn=OTHER_TABLE,
                columns=["Amount", "EventID"],
                grain_candidates=["EventID"],
            ),
        ],
        b_snapshot_ref="wave5-dual",
    )
    for chosen in (TABLE, OTHER_TABLE):
        choice_receipt = _item(source_tables=[chosen], grain_columns=["EventID"])
        choice_parent = _verified("formula", FORMULA, 1, raw=conflict_doc, items=[choice_receipt])
        assert document_variants([choice_parent], conflict_doc, {}, {})[0] == []
        plan = NativePlan(
            {},
            [choice_parent],
            True,
            zone_b_catalog=dual_catalog,
            document_texts={("a", "v1"): conflict_doc},
        )
        assert plan.build() == [] and not plan.docs
        assert choice_parent.destination == "review_blocker"

    # SQL NOT inside a formula (CASE WHEN NOT ...) still allows corroborating its own operand.
    case_formula = "SUM(CASE WHEN NOT Category IN ('X') THEN Amount ELSE 0 END)"
    case_doc = "\n".join(
        [
            case_formula,
            "## 涉及字段",
            "| 字段 | 来源表 | 用途 |",
            "| --- | --- | --- |",
            f"| Amount | {TABLE} | — |",
            "## 物理粒度",
            "- EventID",
        ]
    )
    ok_receipt = dict(
        receipt(formula=case_formula, formula_span=case_formula),
        source_tables=[TABLE],
        grain_columns=["EventID"],
    )
    case_parent = _verified(
        "formula", case_formula, 1, raw=case_doc, items=[ok_receipt], formula=case_formula
    )
    candidates, _ = document_variants([case_parent], case_doc, {}, {})
    assert len(candidates) == 1 and candidates[0].evidence.source_tables == [TABLE]


@pytest.mark.parametrize(
    "header,row",
    [
        ("| 字段 | 业务名称 | 用途 |", f"| Amount | 金额 | {TABLE} |"),
        ("| 字段 | 来源表 | 来源表 |", f"| Amount | {TABLE} | {TABLE} |"),
        ("| 字段 | 来源表 |", "| Amount | — |"),
    ],
)
def test_malformed_or_ambiguous_field_headers_blocked_even_with_linked_mention(header, row):
    document = "\n".join([FORMULA, "## 涉及字段", header, "| --- | --- | --- |", row])
    formula = _verified("formula", FORMULA, 1, raw=FORMULA, items=[])
    peer = _with_linked(
        _verified("definition", row, 5, raw=row),
        dict(proposed_table_ref=TABLE),
    )
    candidates, _ = document_variants([formula, peer], document, {}, {})
    assert len(candidates) == 1 and candidates[0].evidence.source_tables == []

    # Headerless row in ## 涉及字段 with linked table must also be rejected.
    headerless = "\n".join([FORMULA, "## 涉及字段", f"| Amount | {TABLE} | — |"])
    peer_hl = _with_linked(
        _verified("definition", f"| Amount | {TABLE} | — |", 3, raw=f"| Amount | {TABLE} | — |"),
        dict(proposed_table_ref=TABLE),
    )
    candidates, _ = document_variants([formula, peer_hl], headerless, {}, {})
    assert len(candidates) == 1 and candidates[0].evidence.source_tables == []


def test_sliced_row_and_cross_candidate_linked_pairs_are_rejected():
    row = f"| Amount | {TABLE} | — |"
    document = "\n".join(
        [FORMULA, "## 涉及字段", "| 字段 | 来源表 | 用途 |", "| --- | --- | --- |", row]
    )
    formula = _verified("formula", FORMULA, 1, raw=FORMULA, items=[])
    peer = _with_linked(
        _verified("definition", f"| Amount | {TABLE} |", 5, raw=f"| Amount | {TABLE} |"),
        dict(proposed_table_ref=TABLE),
    )
    source = peer.sources[0]
    source.anchor.update(start_offset=2, end_offset=2 + len(f"Amount | {TABLE}"))
    source.fingerprint = evidence_fingerprint(source.anchor, f"Amount | {TABLE}")
    candidates, _ = document_variants([formula, peer], document, {}, {})
    assert len(candidates) == 1 and candidates[0].evidence.source_tables == []

    # N2: Field from candidate A + table from candidate B must not cross-corroborate.
    cross = _with_linked(
        _verified("definition", "来源说明", 5, raw=row),
        dict(proposed_table_ref=TABLE, physical_column="Other"),
        dict(proposed_table_ref=OTHER_TABLE, physical_column="Amount"),
    )
    candidates, _ = document_variants([formula, cross], document, {}, {})
    assert len(candidates) == 1 and candidates[0].evidence.source_tables == []


@pytest.mark.parametrize(
    "mapping_candidate",
    [
        dict(proposed_table_ref=TABLE, proposed_column="Amount"),
        dict(proposed_table_ref=TABLE, proposed_columns=["Amount"]),
        dict(proposed_table_ref=TABLE, verified_b_column_name="Amount"),
    ],
)
def test_multi_source_explicit_mapping_definition_is_not_absorbed(mapping_candidate):
    row = f"| Amount | {TABLE} | — |"
    document = "\n".join(
        [
            FORMULA,
            "金额指事件金额。",
            "## 涉及字段",
            "| 字段 | 来源表 | 用途 |",
            "| --- | --- | --- |",
            row,
            "## 涉及表",
            f"- `{TABLE}`",
            "## 物理粒度",
            "- EventID",
        ]
    )
    formula = _verified(
        "formula",
        FORMULA,
        1,
        raw=document,
        items=[_item(source_tables=[TABLE], grain_columns=["EventID"])],
    )
    # Source 1 carries explicit column mapping; source 2 anchors the ## 涉及字段 row and
    # independently corroborates Amount + TABLE so disabling explicit_mapping would absorb it.
    mapped = _verified(
        "definition",
        f"Amount 来自 {TABLE}，指事件金额。",
        2,
        raw="金额指事件金额。",
        target="事件金额说明",
    )
    mapped.sources[0].rules[0]["mention_ids"] = ["m_map"]
    mapped.sources[0].mentions = [
        dict(mention_id="m_map", physical_candidates=[mapping_candidate])
    ]
    anchor2 = dict(mapped.sources[0].anchor, start_line=6, end_line=6)
    link2 = dict(fingerprint=semantic_fingerprint(mapped.statement), physical_evidence=[])
    mapped.sources.append(
        Evidence(
            anchor=anchor2,
            fingerprint=evidence_fingerprint(anchor2, row),
            mentions=[],
            rules=[link2],
        )
    )
    candidates, _ = document_variants([formula, mapped], document, {}, {})
    assert len(candidates) == 1 and mapped not in candidates[0].peers

    # Also verify blocked mentions, conflicting tables, and ambiguous owners.
    blocked = _with_linked(
        _verified("definition", row, 6, raw=row),
        dict(proposed_table_ref=TABLE, physical_mapping_blocked=True),
    )
    plain_formula = _verified("formula", FORMULA, 1, raw=FORMULA, items=[])
    candidates, _ = document_variants([plain_formula, blocked], document, {}, {})
    assert len(candidates) == 1 and candidates[0].evidence.source_tables == []

    doc_ambig = document + "\nSUM(Category)\n"
    f1 = _verified("formula", FORMULA, 1, raw=FORMULA, items=[], target="指标甲")
    f2 = _verified("formula", "SUM(Category)", 11, raw="SUM(Category)", items=[], target="指标乙")
    untargeted = _verified("definition", row, 6, raw=row, target="字段说明", object="Amount")
    candidates, ambiguous_peers = document_variants([f1, f2, untargeted], doc_ambig, {}, {})
    assert untargeted in ambiguous_peers and all(c.ambiguous for c in candidates)


@pytest.mark.parametrize("assertion", ["- 仅统计已确认订单", "仅统计已确认订单"])
def test_bullet_normalized_note_only_filter_is_attached_without_changing_evidence(assertion):
    text = "\n".join([FORMULA, "## 补充过滤", "- 仅统计已确认订单"])
    formula = _verified("formula", FORMULA, 1, raw=FORMULA, items=[])
    note = _verified("filter", assertion, 3, raw="- 仅统计已确认订单")
    candidates, ambiguous = document_variants([formula, note], text, {}, {})
    assert not ambiguous and len(candidates) == 1
    assert any(row.notes == ["仅统计已确认订单"] for row, _, _ in candidates[0].rows)
    assert note.sources[0].anchor["start_line"] == 3

    # Unrecoverable WHERE rows must still not be converted into safe note-only VariantRows.
    where_text = "\n".join([FORMULA, "## WHERE 过滤条件", "- 仅统计已确认订单"])
    note_unrec = _verified("filter", "- 仅统计已确认订单", 3, raw="- 仅统计已确认订单")
    candidates, _ = document_variants([formula, note_unrec], where_text, {}, {})
    assert len(candidates) == 1 and note_unrec not in candidates[0].peers


def test_native_plan_positive_control_has_four_layers_and_validates():
    parent = claim(text="SUM(Amount)", target="CRV供采差价CNY")
    parent.sources[0].rules = [
        dict(
            fingerprint=semantic_fingerprint(parent.statement),
            physical_evidence=[
                dict(
                    candidate_id="crv",
                    formula="SUM(Amount)",
                    formula_span="SUM(Amount)",
                    source_tables=[TABLE],
                    grain_columns=["EventID"],
                    dimensions=["Category"],
                    filters=[
                        dict(kind=kind, expression=row.split("|")[1].strip(), source_span=row)
                        for row, kind in zip(
                            CRV_ROWS,
                            ("REQUIRED", "EXPLORATORY", "EXPLORATORY", "EXAMPLE"),
                            strict=True,
                        )
                    ],
                )
            ],
        )
    ]
    dim = definition(
        dict(proposed_table_ref=TABLE, proposed_column="Category"),
        target="业务分类",
        text="业务分类指事件类别。",
        business_domain="统计",
        object="事件",
        applicable_scope="全部",
    )
    document = (
        CRV_DOCUMENT
        + "## 维度可拆解性\n| 维度 | 可拆 | 来源 | 限制 |\n|---|---|---|---|\n"
        + "| Category | ✅ | GROUP BY | — |\n"
        + FIELD_LABELS
        + "## 公式\nSUM(Amount)\n"
    )
    freeze_claim(parent, document)
    lines = {
        ("a", "v1"): {
            i: SourceSpan(doc_id="a", version_id="v1", start_line=i, end_line=i)
            for i, _ in enumerate(document.splitlines(), 1)
        }
    }
    plan = NativePlan(
        {},
        [parent, dim],
        True,
        zone_b_catalog=pinned(),
        document_texts={("a", "v1"): document},
        document_lines=lines,
    )
    assert plan.build(), plan.review_blockers
    assert parent.destination == "metric"
    paths = set(plan.docs)
    assert any(p.startswith("ontology/") and p.endswith(".ontology.yaml") for p in paths)
    assert any(
        p.startswith("semantic_models/") and p.endswith(".semantic_model.yaml") for p in paths
    )
    assert any(p.startswith("mappings/") and p.endswith(".mapping.yaml") for p in paths)
    assert any(p.startswith("knowledge/") and p.endswith(".md") for p in paths)
    assert any(asset.kind == "metric" for asset in plan.assets.values())
    assert any(asset.kind == "binding" for asset in plan.assets.values())
    assert any(asset.kind == "knowledge" for asset in plan.assets.values())
    assert plan.bindings
    assert not list(validate_tree(plan.docs, "warehouse"))
