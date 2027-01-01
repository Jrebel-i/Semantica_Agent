"""Pinned warehouse SQL variants, native candidates and human review."""

import json
import re
from types import SimpleNamespace

import pytest
from native_adp_helpers import REVIEW, data
from sqlalchemy import select
from test_document_snapshots import confirm, stage
from test_frozen_sources import publish
from test_native_knowledge_topics import commit, decide
from test_native_knowledge_topics import sources as sources
from test_zone_b_publication import BASE
from test_zone_b_publication import warehouse as warehouse

from semantica_agent.core.errors import AppError
from semantica_agent.modules.distillation.evidence_identity import (
    Narrative,
    Rule,
    evidence_fingerprint,
    semantic_fingerprint,
)
from semantica_agent.modules.distillation.evidence_ledger import Evidence, Run, coverage, create
from semantica_agent.modules.distillation.frozen_sources import freeze_sources
from semantica_agent.modules.distillation.models import DistillationProposal, DistillationRevision
from semantica_agent.modules.distillation.native_plan import Claim, NativePlan, PlanBlocker
from semantica_agent.modules.distillation.sql_variant_admission import (
    PinnedZoneBCatalog,
    SqlVariantEvidence,
    prove_sql_variant,
    stable_variant_metric_ref,
)
from semantica_agent.modules.distillation.sql_variant_plan import (
    VariantRow,
    document_variants,
    extract_sql_variant_evidence,
    supported_dimensions,
    variant_siblings,
)
from semantica_agent.modules.distillation.statement_identity import same_metric
from semantica_agent.modules.distillation.synthesis_draft import check_routes, materialize
from semantica_agent.modules.documents.models import ZoneADocumentVersion
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.semantics.ledger import analyze
from semantica_agent.modules.semantics.mapping_types import build_assets
from semantica_agent.modules.semantics.models import ZoneCFile
from semantica_agent.modules.semantics.native import validate_tree
from semantica_agent.modules.semantics.validator import numeric_aggregate_fields
from semantica_agent.modules.warehouse.models import DtbPullBatch, DtbPullConfig, ZoneBTableSnapshot
from semantica_agent.modules.warehouse.snapshot_store import publish as publish_tables

TABLE = "hive.demo.events"
FORMULA = "SUM(CASE WHEN category IN ('A') THEN amount ELSE 0 END)"
FILTER = "| category = 'A' | default scope >=90% fixed |"
DIMENSION = "| category | ✅ | GROUP BY | 分组 |"
DOCUMENT = f"""## 涉及表
- `{TABLE}`
## 涉及字段
| 字段 | 表 |
| --- | --- |
| Amount | demo.events |
## WHERE 过滤条件
| 条件 | 说明 |
| --- | --- |
{FILTER}
| DayKey = '<time>' | 值仅示例 |
## 维度可拆解性
{DIMENSION}
| Amount | ❌ | — | (未检测) |
## 物理粒度
- EventID
"""


def claim(kind="formula", text=FORMULA, doc="a", line=2, target="合计"):
    conditions = (
        [cell.strip().strip("`") for cell in text.strip().strip("|").split("|") if cell.strip()]
        if kind == "filter" and "|" in text
        else []
    )
    statement = Rule(
        target=target,
        business_domain="统计",
        object="事件",
        applicable_scope="全部",
        effective_from=None,
        effective_to=None,
        statement_type=kind,
        assertion=text,
        formula=text if kind == "formula" else None,
        unit="元",
        precision="不适用",
        grain="不适用",
        conditions=conditions,
        exceptions=[],
    )
    anchor = dict(project_id="demo", doc_id=doc, version_id="v1", start_line=line, end_line=line)
    return Claim(statement, [SimpleNamespace(anchor=anchor)])


def freeze_claim(parent, text, first=1):
    source = parent.sources[0]
    anchor = dict(source.anchor, section_id="s", parser_version="v1", start_line=first,
                  end_line=first + len(text.splitlines()) - 1)
    excerpt = "\n".join(text.splitlines())
    parent.sources = [Evidence(anchor=anchor, fingerprint=evidence_fingerprint(anchor, excerpt),
                               rules=source.rules, mentions=[])]


def pinned(table=TABLE):
    return PinnedZoneBCatalog.from_tables(
        [
            dict(
                table_fqn=table,
                columns=["Amount", "Category", "EventID", "DayKey"],
                grain_candidates=["EventID"],
                partition_columns=["DayKey"],
            )
        ],
        b_snapshot_ref="snapshot",
    )


def _pinned_document_plan(docs, claims, text, *, doc="a"):
    return NativePlan(
        docs, claims, True, zone_b_catalog=pinned(), document_texts={(doc, "v1"): text}
    )


FIELD_LABELS = """## 涉及字段
| 字段 | 业务名称 |
|---|---|
| Category | 事件类别 |
| Amount | 订单金额 |
| DayKey | 统计日期 |
"""

CRV_ROWS = [
    "| Category = 'A' | 业务默认筛选(≥90%固定) |",
    "| Amount > 10 | 业务筛选(不固定) |",
    "| Amount > 20 | 业务筛选(不固定) |",
    "| DayKey = '<time>' | 时间筛选(值仅示例) |",
]
CRV_DOCUMENT = DOCUMENT.replace(FILTER + "\n| DayKey = '<time>' | 值仅示例 |", "\n".join(CRV_ROWS))


@pytest.mark.parametrize("structured", [False, "row", "predicate"])
@pytest.mark.parametrize("pending", [False, True])
def test_crv_filter_facts(structured, pending):
    from semantica_agent.modules.distillation.topic_evidence import SourceSpan

    parent = claim(text="SUM(Amount)", target="CRV供采差价CNY")
    if structured:
        filters = [
            dict(
                kind=kind,
                expression=row.split("|")[1].strip(),
                source_span=row if structured == "row" else row.split("|")[1].strip(),
            )
            for row, kind in zip(
                CRV_ROWS, ("REQUIRED", "EXPLORATORY", "EXPLORATORY", "EXAMPLE"), strict=True
            )
        ]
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
                        filters=filters,
                    )
                ],
            )
        ]
    document = CRV_DOCUMENT + "## 公式\nSUM(Amount)\n"
    if structured:
        freeze_claim(parent, document)
    lines = {
        i: SourceSpan(doc_id="a", version_id="v1", start_line=i, end_line=i)
        for i, _ in enumerate(document.splitlines(), 1)
    }
    plan = NativePlan(
        {},
        [parent],
        True,
        zone_b_catalog=pinned("hive.demo.other" if pending else TABLE),
        document_texts={("a", "v1"): document + (FIELD_LABELS if pending else "")},
        document_lines={("a", "v1"): lines},
    )
    assert plan.build(), plan.review_blockers
    assert not list(validate_tree(plan.docs, "warehouse"))
    metric = plan.assets[parent.ref]
    assert metric.kind == ("pending_metric" if pending else "metric")
    assert metric.payload.get("required_filters", []) == ([] if pending else ["category = 'A'"])
    (link,) = metric.payload["knowledge_refs"]
    topic = plan.assets[link["ref"]].payload
    paragraphs = topic["markdown"].strip().split("\n\n")[1:]
    assert len(paragraphs) == len(plan.bindings) == 4
    assert "等于「A」" in paragraphs[0] and "业务默认筛选(≥90%固定)" in paragraphs[0]
    assert ("Category" in paragraphs[0]) != pending
    if pending:
        assert "事件类别" in paragraphs[0] and "订单金额" in paragraphs[1]
        assert "统计日期" in paragraphs[3] and "DayKey" not in topic["markdown"]
    assert not any(
        token in topic["markdown"] for token in (TABLE, "初次抽查", "互斥", "同时生效", "不可取消")
    )
    for index, threshold in enumerate((10, 20), 1):
        assert f"严格大于 {threshold}（不包含等于 {threshold}）" in paragraphs[index]
        assert "可选" in paragraphs[index]
        assert ("Amount" in paragraphs[index]) != pending
    assert "示例" in paragraphs[3] and "<time>" not in topic["markdown"]
    assert [b.source_evidence_refs[0].start_line for b in plan.bindings] == [
        CRV_DOCUMENT.splitlines().index(row) + 1 for row in CRV_ROWS
    ]


def _filter_plan(rows, *, filters=None, catalog=None, docs=("a",), extra=""):
    from semantica_agent.modules.distillation.topic_evidence import SourceSpan

    claims, texts, lines = [], {}, {}
    for doc in docs:
        parent = claim(text="SUM(Amount)", doc=doc)
        claims.append(parent)
        if filters is not None:
            parent.sources[0].rules = [
                dict(
                    fingerprint=semantic_fingerprint(parent.statement),
                    physical_evidence=[
                        dict(
                            candidate_id="metric",
                            formula="SUM(Amount)",
                            formula_span="SUM(Amount)",
                            source_tables=[TABLE],
                            grain_columns=["EventID"],
                            filters=[dict(kind=k, expression=p, source_span=p) for k, p in filters],
                        )
                    ],
                )
            ]
        text = (
            SINGLE_TABLE + "## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n" + rows + "\n" + extra
        )
        if filters is not None:
            text += "\n## 公式\nSUM(Amount)\n"
            freeze_claim(parent, text)
        texts[doc, "v1"] = text
        lines[doc, "v1"] = {
            i: SourceSpan(doc_id=doc, version_id="v1", start_line=i, end_line=i)
            for i, _ in enumerate(text.splitlines(), 1)
        }
    plan = NativePlan(
        {},
        claims,
        True,
        zone_b_catalog=catalog or pinned(),
        document_texts=texts,
        document_lines=lines,
    )
    plan.build()
    return plan, claims[0]


@pytest.mark.parametrize(
    "label,kind",
    [
        ("必须执行", "required"),
        ("强制", "required"),
        ("仅限", "required"),
        ("可选筛选", "exploratory"),
        ("可选业务过滤", "exploratory"),
        ("非固定", "exploratory"),
        ("optional", "exploratory"),
        ("业务默认筛选，可取消", "default_adjustable"),
        ("默认范围允许取消", "default_adjustable"),
        ("默认可调整", "default_adjustable"),
        ("默认可切换", "default_adjustable"),
        ("业务默认筛选(≥90%固定)", "default_freq"),
        ("default scope >=90% fixed", "default_freq"),
    ],
)
def test_filter_role_and_public_scope(label, kind):
    plan, parent = _filter_plan(f"| Amount > 10 | {label} |")
    assert parent.destination == "metric", parent.reason
    assert parent.delivered_facts[0].kind == kind
    required = plan.assets[parent.ref].payload.get("required_filters", [])
    assert required == (["amount > 10"] if kind in ("required", "default_freq") else [])
    if kind != "required":
        topic = next(v["markdown"] for p, v in plan.docs.items() if p.endswith(".md"))
        assert "Amount严格大于 10" in topic
        if kind == "default_freq":
            assert "原文标注为默认固定筛选，如特定场景允许取消须另行确认" in topic
        elif kind == "default_adjustable":
            assert label in topic


@pytest.mark.parametrize(
    "label",
    ["历史频次 90%", "约90%查询使用", "频次≥90%（未确认是否必选）", "默认筛选", "默认范围"],
)
def test_frequency_needs_confirmation(label):
    plan, parent = _filter_plan(f"| Amount > 10 | {label} |")
    assert parent.blocker_code == "FILTER_MANDATORY_UNPROVEN" and not plan.docs
    assert "原文仅给出历史频次，无法判定是否为强制过滤或可调整默认，请补充确认" in parent.reason


def test_structured_filter_blocks_missing_condition_table_row():
    plan, parent = _filter_plan("| — | 必须筛选 |", filters=[])
    assert not plan.docs and parent.blocker_code in {
        "FILTER_CONDITION_MISSING",
        "FILTER_EVIDENCE_MISMATCH",
    }


def test_merged_anchors_preserve_delivered_fact_spans_for_reanalysis_preview():
    from types import SimpleNamespace

    from semantica_agent.modules.distillation.synthesis_preview import merged_anchors

    row = "| Amount > 10 | 必须执行 |"
    plan, parent = _filter_plan(row)
    assert parent.destination == "metric"
    evidence_row = SimpleNamespace(
        fingerprint="fp",
        anchor=dict(project_id="demo", doc_id="a", version_id="v1", start_line=2, end_line=2),
        rules=[
            dict(
                destination=parent.destination,
                target_ref=parent.ref,
                delivered_facts=[f.model_dump(mode="json") for f in parent.delivered_facts],
            )
        ],
    )
    run = SimpleNamespace(project_id="demo", run_id="r1", source="migration")
    anchors = merged_anchors(None, run, merged_rows=[evidence_row])
    assert {a.start_line for a in anchors.values()} == {2, 8}


@pytest.mark.parametrize(
    "predicate,kind",
    [("Amount > 10", None), ("Category = 'A'", "EXPLORATORY"), ("Amount > 10", "EXAMPLE")],
)
def test_structured_filter_cannot_omit_or_reverse_required(predicate, kind):
    plan, parent = _filter_plan(
        f"| {predicate} | 必须执行 |", filters=[(kind, predicate)] if kind else []
    )
    assert not plan.docs and parent.blocker_code == "FILTER_EVIDENCE_MISMATCH"


def test_sibling_filter_role_does_not_become_an_uncompiled_obligation():
    for label in ("可选筛选", "默认范围允许取消"):
        row = f"| Amount > 10 | {label} |"
        text = SINGLE_TABLE + "## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n" + row
        parent = claim()
        plan = _pinned_document_plan({}, [parent, claim("filter", row, line=8)], text)
        assert plan.build() and parent.destination == "metric", parent.reason
        assert not plan.assets[parent.ref].payload.get("required_filters")


def test_structured_repeat_owns_both_lines_or_blocks_conflict():
    row = "| Amount > 10 | 业务筛选(不固定)，赠品除外 |"
    filters = [("EXPLORATORY", "Amount > 10")]
    plan, parent = _filter_plan(row + "\n" + row, filters=filters)
    assert parent.destination == "metric"
    assert [s.start_line for s in plan.bindings[0].source_evidence_refs] == [8, 9]
    assert "赠品除外" in plan.assets[parent.delivered_facts[0].knowledge_ref].payload["markdown"]
    plan, parent = _filter_plan(row + "\n" + row.replace("赠品", "正品"), filters=filters)
    assert not plan.docs and parent.blocker_code == "FILTER_EVIDENCE_MISMATCH"


def test_structured_filter_cannot_borrow_another_metrics_row():
    row = "| Amount > 10 | 业务筛选(不固定)，赠品除外 |"
    plan, parent = _filter_plan(row, filters=[("EXPLORATORY", "Amount > 10")])
    other = claim(target="另一指标", text="AVG(Amount)")
    ambiguous = NativePlan(
        {},
        [parent, other],
        True,
        zone_b_catalog=pinned(),
        document_texts=plan.document_texts,
        document_lines=plan.document_lines,
    )
    ambiguous.build()
    assert parent.blocker_code == "FILTER_EVIDENCE_MISMATCH" and not other.ref


def test_two_structured_metrics_keep_separate_explicit_rows():
    rows = ["| Amount > 10 | 必须执行 |", "| Amount > 20 | 必须执行 |"]
    source = "\n".join(rows)
    plan, _ = _filter_plan(source)
    body = plan.document_texts["a", "v1"].replace("## 粒度\n- EventID", "物理粒度为 EventID")
    document = "SUM(Amount)\n" + body + "## 公式\nSUM(Amount)\n" + SINGLE_TABLE
    claims = []
    for index, row in enumerate(rows):
        item = claim(target=f"指标{index}", text="SUM(Amount)")
        item.sources[0].rules = [
            dict(
                fingerprint=semantic_fingerprint(item.statement),
                physical_evidence=[
                    dict(
                        candidate_id=f"metric{index}",
                        formula="SUM(Amount)",
                        formula_span="SUM(Amount)",
                        source_tables=[TABLE],
                        grain_columns=["EventID"],
                        filters=[
                            dict(
                                kind="REQUIRED",
                                expression=row.split("|")[1].strip(),
                                source_span=row,
                            )
                        ],
                    )
                ],
            )
        ]
        first, last = (1, 8) if index == 0 else (9, None)
        freeze_claim(item, "\n".join(document.splitlines()[first - 1:last]), first)
        claims.append(item)
    combined = NativePlan(
        {},
        claims,
        True,
        zone_b_catalog=pinned(),
        document_texts={("a", "v1"): document},
        document_lines=plan.document_lines,
    )
    assert combined.build() and not combined.review_blockers
    assert [c.delivered_facts[0].spans[0].start_line for c in claims] == [8, 9]
    assert [combined.assets[c.ref].payload["required_filters"] for c in claims] == [
        ["amount > 10"],
        ["amount > 20"],
    ]


def test_required_filters_need_facts_even_when_empty():
    from semantica_agent.modules.distillation.filter_facts import verify_delivered_facts

    assert not verify_delivered_facts({"required_filters": ["amount > 10"]}, [], [])["ok"]


@pytest.mark.parametrize(
    "op,word", [(">", "严格大于"), (">=", "大于等于"), ("<=", "小于等于"), ("=", "等于")]
)
def test_example_function_preserves_comparison(op, word):
    plan, parent = _filter_plan(
        f"| DayKey {op} STR_TO_TIME('<time>', '%Y-%m-%d %H:%M:%S') | 时间筛选(值仅示例) |"
    )
    assert parent.destination == "metric", parent.reason
    text = plan.assets[parent.delivered_facts[0].knowledge_ref].payload["markdown"]
    assert word + "示例值" in text and "<time>" not in text


def test_non_formula_column_not_in_is_optional():
    plan, parent = _filter_plan("| Category NOT IN ('A','B') | 可选筛选 |")
    assert parent.destination == "metric", parent.reason
    assert not plan.assets[parent.ref].payload.get("required_filters")
    assert "不属于" in plan.assets[parent.delivered_facts[0].knowledge_ref].payload["markdown"]


@pytest.mark.parametrize("tamper", ["remove", "move"])
def test_required_filter_row_signed_without_topic(warehouse, sources, tamper):
    client, _, factory, _ = warehouse
    document = (
        f"## 涉及表\n- {TABLE}\n## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n"
        "| Amount > 10 | 必须执行 |\n## 粒度\n- EventID\n"
    )
    context = setup_release(warehouse, document)
    with factory.begin() as db:
        run = merged_run(db, context)
        materialize(db, run, settings=client.app.state.settings, user_id=run.user_id)
        proposal = db.get(DistillationProposal, run.proposal_id)
        revision = db.scalar(select(DistillationRevision).filter_by(proposal_id=run.proposal_id))
        items = json.loads(revision.evidence_items_json)
        assert {s["start_line"] for s in items} == {4, 10}
        assert not json.loads(revision.impact_summary_json).get("topic_evidence")
        check_routes(db, proposal, [run])
        row = next(s for s in items if s["start_line"] == 10)
        if tamper == "remove":
            items.remove(row)
        else:
            row.update(start_line=9, end_line=9)
        revision.evidence_items_json = json.dumps(items)
        # Exercise the route check independently of the revision digest guard.
        from semantica_agent.modules.distillation.usecases import _revision_digest

        revision.evidence_sha256 = _revision_digest(
            revision, json.loads(revision.impact_summary_json)
        )
        with pytest.raises(AppError) as error:
            check_routes(db, proposal, [run])
        assert error.value.code == "SYNTHESIS_UNRESOLVED"


def test_all_missing_rows_reach_run_diagnostics(warehouse, sources):
    document = (
        SINGLE_TABLE
        + "## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n| — | 必须筛选 |\n| — | 必选条件 |"
    )
    context = setup_release(warehouse, document)
    with warehouse[2].begin() as db:
        run = merged_run(db, context)
        materialize(db, run, settings=warehouse[0].app.state.settings, user_id=run.user_id)
        assert run.blocker_code == "FILTER_CONDITION_MISSING"
        assert "第 12 行" in run.blocker and "第 13 行" in run.blocker
        assert len(run.blocker_details["missing_conditions"]) == 2


def test_all_missing_filter_rows_are_reported():
    _, parent = _filter_plan("| — | 必须筛选 |\n| — | 必选条件 |")
    messages = list(parent.diagnostics.values())
    assert len(messages) == 2 and "第 8 行" in messages[0] and "第 9 行" in messages[1]


@pytest.mark.parametrize("bad_column", [False, True])
def test_same_batch_dimension_binding(bad_column):
    from test_migration_mappings import definition

    dim = definition(
        dict(proposed_table_ref=TABLE, proposed_column="missing" if bad_column else "Category"),
        target="业务分类",
        text="业务分类指事件类别。",
        business_domain="统计",
        object="事件",
        applicable_scope="全部",
    )
    parent = claim()
    # Fail after one valid mapping to check rollback of already staged bindings.
    other = definition(
        dict(proposed_table_ref=TABLE, proposed_column="EventID"),
        target="事件编号",
        text="事件编号标识事件。",
        business_domain="统计",
        object="事件",
        applicable_scope="全部",
    )
    plan = _pinned_document_plan({}, [parent, other, dim], DOCUMENT)
    if bad_column:
        with pytest.raises(PlanBlocker):
            plan.build()
        assert not plan.docs and not plan.physical and not plan.bindings and not dim.mapping_refs
        assert not other.mapping_refs and not parent.ref and not plan.sql_variant_refs
        return
    assert plan.build() and not list(validate_tree(plan.docs, "warehouse"))
    (binding,) = dim.mapping_refs
    asset = plan.assets[parent.ref]
    assert plan.assets[binding].dataset == asset.dataset
    assert asset.payload["supported_dimensions"] == [plan.assets[binding].payload["concept_ref"]]
    replay = _pinned_document_plan(plan.docs, [parent, other, dim], DOCUMENT)
    assert replay.build() == [] and parent.destination == "reuse"
    assert (
        replay.assets[parent.ref].payload["supported_dimensions"]
        == asset.payload["supported_dimensions"]
    )


def test_repeated_filter_combines_only_matching_anchors_and_rejects_legacy_topic():
    from semantica_agent.modules.distillation.topic_evidence import SourceSpan
    from semantica_agent.modules.semantics.topics import parse_topic

    text = CRV_DOCUMENT.replace(CRV_ROWS[1], CRV_ROWS[1] + "\n" + CRV_ROWS[1])
    lines = {
        i: SourceSpan(doc_id="a", version_id="v1", start_line=i, end_line=i)
        for i, _ in enumerate(text.splitlines(), 1)
    }

    def build(docs):
        plan = NativePlan(
            docs,
            [claim()],
            True,
            zone_b_catalog=pinned(),
            document_texts={("a", "v1"): text},
            document_lines={("a", "v1"): lines},
        )
        plan.build()
        return plan

    plan = build({})
    assert [len(b.source_evidence_refs) for b in plan.bindings] == [1, 2, 1, 1]
    assert [s.start_line for s in plan.bindings[1].source_evidence_refs] == [11, 12]
    path = next(p for p in plan.docs if p.endswith(".md"))
    assert plan.docs[path]["markdown"].count("严格大于 10") == 1
    legacy = parse_topic(path, "# 合计\n\n业务默认筛选(≥90%固定)；业务筛选(不固定)\n")
    replay = build({**plan.docs, path: legacy})
    assert replay.review_blockers[0]["code"] == "TOPIC_CONFLICT"
    assert not replay.sql_variant_refs and not replay.bindings


@pytest.mark.parametrize(
    "predicate, wording",
    [
        ("Amount > 10", "严格大于 10"),
        ("Amount >= 10", "大于等于 10"),
        ("Amount < 10", "严格小于 10"),
        ("Amount <= 10", "小于等于 10"),
        ("Category = 'A'", "等于「A」"),
        ("Category != 'A'", "不等于「A」"),
        ("Category IN ('A','B')", "「A」、「B」"),
        ("Category IS NULL", "为空"),
        ("Category IS NOT NULL", "不为空"),
    ],
)
def test_filter_description_checks_exact_relation_without_topic(predicate, wording):
    from semantica_agent.modules.distillation.filter_facts import verify_delivered_facts

    text = (
        SINGLE_TABLE
        + f"## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n| {predicate} | 业务筛选(不固定) |\n"
    )
    parent = claim()
    plan = _pinned_document_plan({}, [parent], text)
    assert plan.build()
    payload = plan.assets[parent.ref].payload
    assert wording in payload["description"] and not payload.get("required_filters")
    edited = dict(payload, description=payload["description"].replace(wording, "业务筛选"))
    assert not verify_delivered_facts(edited, [], parent.delivered_facts)["ok"]


def test_example_window_and_short_exception_keep_their_meaning():
    text = CRV_DOCUMENT.replace("时间筛选(值仅示例)", "时间筛选(值仅示例)，窗口不含当天").replace(
        "<time>", "2025-01-01"
    )
    text = text.replace(CRV_ROWS[1], "| Amount > 10 | 业务筛选(不固定)，赠品除外 |")
    parent = claim()
    plan = _pinned_document_plan({}, [parent], text)
    assert plan.build()
    metric = plan.assets[parent.ref].payload
    assert metric["required_filters"] == ["category = 'A'"]
    assert "窗口不含当天" in metric["description"] and "赠品除外" in metric["description"]
    assert "仅作示例" in metric["description"]


def test_distinct_filters_in_two_documents_do_not_merge():
    claims = [claim(), claim("filter", FILTER), claim("definition", DIMENSION), claim(doc="b")]
    texts = {("a", "v1"): DOCUMENT, ("b", "v1"): DOCUMENT.replace("'A'", "'B'")}
    plan = NativePlan({}, claims, True, zone_b_catalog=pinned(), document_texts=texts)
    plan.build()
    assert not list(validate_tree(plan.docs, "warehouse"))
    assert {c.destination for c in claims} == {"metric"}
    assert claims[0].ref == claims[1].ref == claims[2].ref != claims[3].ref
    assert plan.sql_variant_refs == {
        stable_variant_metric_ref("统计", "合计", [f"category = '{value}'"]) for value in "AB"
    }
    assert not any(path.startswith(("ontology/", "mappings/")) for path in plan.docs)
    (model,) = [doc for path, doc in plan.docs.items() if path.startswith("semantic_models/")]
    assert len(model["datasets"][0]["metrics"]) == 2
    for metric in model["datasets"][0]["metrics"]:
        assert "supported_dimensions" not in metric["nonportable_extensions"][0]["data"]


@pytest.mark.parametrize(
    "text, expected",
    [
        (FORMULA, {"amount"}),
        (FORMULA[:-1] + " * rate)", {"amount", "rate"}),
        ("AVG(CASE WHEN flag = 1 THEN amount ELSE other END)", {"amount", "other"}),
        ("ROUND(SUM(amount + tax), 2)", {"amount", "tax"}),
        ("MIN(status) + COUNT(status) + MAX((status))", set()),
        ("COUNT(COALESCE(col_a, 0))", {"col_a"}),
        ("MIN(NULLIF(col_b, 0))", {"col_b"}),
        ("MAX(-col_a)", {"col_a"}),
        ("COUNT(col_a / col_b)", {"col_a", "col_b"}),
        ("MIN(CASE WHEN flag = 'X' THEN col_a ELSE 0 END)", {"col_a"}),
        ("MAX(CASE WHEN flag = 1 THEN col_a * col_b ELSE 0 END)", {"col_a", "col_b"}),
        ("SUM(amount)", {"amount"}),
        ("SUM(current_time)", {"current_time"}),
        ("AVG(current_time)", {"current_time"}),
        ("SUM(current_time) + SUM(amount)", {"current_time", "amount"}),
        ("SUM(CASE col WHEN 'A' THEN amount ELSE 0 END)", {"amount"}),
        ("SUM(CASE WHEN x=1 THEN CASE y WHEN 2 THEN val ELSE tax END END)", {"val", "tax"}),
        ("AVG(t.price) + SUM(s.qty)", {"t.price", "s.qty"}),
        ("SUM(amount) + AVG(", {"amount"}),
    ],
)
def test_numeric_value_fields(text, expected):
    assert numeric_aggregate_fields(text) == expected


def test_partition_collision_casing_and_long_variant_name():
    catalog = PinnedZoneBCatalog.from_tables(
        [
            dict(
                table_fqn=TABLE,
                columns=["Amount", "EventID", "DayKey"],
                grain_candidates=["EventID"],
                partition_columns=["DayKey"],
            )
        ],
        b_snapshot_ref="snapshot",
    )
    evidence = SqlVariantEvidence(
        domain="demo",
        metric_name="total_" * 20,
        formula="SUM(amount)",
        source_table=TABLE,
        grain_columns=["eventid"],
        logical_field_map={"amount": "daykey"},
    )
    assert prove_sql_variant(evidence, catalog).blockers[0].code == "LOGICAL_FIELD_COLLISION"
    evidence.logical_field_map = {"daykey": "ds"}
    admitted = prove_sql_variant(evidence, catalog).admitted
    assert admitted.partition_fields == {"daykey": "ds"}
    assert admitted.physical_column_casing["daykey"] == "DayKey"
    for filters in ([], ["amount > 0"]):
        ref = stable_variant_metric_ref("demo", evidence.metric_name, filters)
        assert ref.count("__") == 1 and len(ref) <= 160
        assert re.fullmatch("[a-zA-Z][a-zA-Z0-9_]{0,47}", ref.split("__")[1])


def setup_release(warehouse, document=DOCUMENT, formula=FORMULA, *, grain="EventID"):
    gateway = warehouse[1]
    gateway.tables_rows = [
        dict(
            gateway.tables_rows[0],
            table_id=number,
            database_name="demo",
            table_name=table,
            column_name=name,
            seq_no=i,
            grain=grain,
            partition_column_list="DayKey",
            data_type="DECIMAL(18,2)" if name == "Amount" else "VARCHAR",
        )
        for number, table in enumerate(["events", "other"], 1)
        for i, name in enumerate(["EventID", "Amount", "Category", "DayKey"], 1)
    ]
    return _publish_release(warehouse, document, formula)


def _publish_release(warehouse, document, formula):
    client, _, factory, root = warehouse
    for name, budget in list(client.app.state.settings.platform_model_budgets.items()):
        if budget.window < 48000:
            client.app.state.settings.platform_model_budgets[name] = budget.model_copy(
                update={"window": 48000}
            )
    batch = data(client.post(BASE + "/trigger"))["batch_id"]
    with factory() as db:
        rows = list(db.scalars(select(ZoneBTableSnapshot).filter_by(batch_id=batch)))
        publish_tables(root, json.loads(db.get(DtbPullBatch, batch).manifest_json), rows)
    data(client.post(f"{BASE}/batches/{batch}/confirm-import"))
    task = stage(client, f"\n统计范围。\n{formula}\n{document}\n## 补充\n", "proj_dw")
    version = confirm(client, client.app.state.settings, task)
    params = publish(client, "proj_dw")
    return freeze_sources(**params), params["user_id"], version["version_id"]


def _new_run(db, user, task, frozen, *, target="合计", source="migration"):
    return create(db, user_id=user, task_id=task, frozen=frozen, target=target, source=source)


def merged_run(db, context, task="first", formula=FORMULA):
    frozen, user, version = context
    run = _new_run(db, user, task, frozen)
    run.phase = "merged"
    add_document(db, run, version, formula)
    return run


def add_document(db, run, version, formula=FORMULA, *, formula_only=False, extra=()):
    doc = db.get(ZoneADocumentVersion, version)
    for kind, text, destination in [
        ("formula", formula, "metric_candidate"),
        ("filter", FILTER, "rule"),
        ("definition", DIMENSION, "rule"),
        *extra,
    ]:
        if text not in doc.normalized_text or (formula_only and kind != "formula"):
            continue
        line = doc.normalized_text.splitlines().index(text.splitlines()[0]) + 1
        if kind == "skip":
            rule = Narrative(
                target=run.target,
                business_domain="统计",
                applicable_scope="全部",
                statement_type="skip",
                assertion=text,
            )
        else:
            rule = claim(kind, text, target=run.target).statement
            if extra:
                rule = rule.model_copy(update={"object": run.target})
                if text.startswith("| 汇总方式"):
                    rule = rule.model_copy(update={"formula": FORMULA})
        key = semantic_fingerprint(rule)
        anchor = dict(
            project_id=run.project_id,
            doc_id=doc.doc_id,
            version_id=version,
            parser_version=doc.parser_version,
            section_id=json.loads(doc.lines_json)[line - 1]["section_id"],
            start_line=line,
            end_line=line + len(text.splitlines()) - 1,
        )
        db.add(
            Evidence(
                run_id=run.run_id,
                fingerprint=evidence_fingerprint(anchor, text),
                anchor=anchor,
                mentions=[dict(mention_id=key)],
                status="MERGED",
                required=True,
                reason="核实",
                rules=[
                    dict(
                        rule=rule.model_dump(),
                        fingerprint=key,
                        mention_ids=[key],
                        destination=destination,
                        status="MERGED",
                        reason="核实",
                    )
                ],
            )
        )
    db.flush()


@pytest.mark.parametrize(
    "business,isolated",
    [(None, False), ("Net = Base * 0.9", True), ("Net = SUM(Amount)", False)],
    ids=["eligible", "single_blocker", "all_blocked"],
)
def test_same_formula_fingerprint_remains_scoped_to_its_document(
    warehouse, sources, business, isolated
):
    client = warehouse[0]
    other = DOCUMENT.replace("'A'", "'B'")
    if business:
        other = other.replace("- EventID", "未核实") + f"\n## 业务\n{business}\n"
    task = stage(client, f"\n统计范围。\n{FORMULA}\n{other}\n## 补充\n", "proj_dw", "other.md")
    second = confirm(client, client.app.state.settings, task)
    context = setup_release(warehouse)
    with warehouse[2]() as db:
        run = merged_run(db, context)
        add_document(db, run, second["version_id"])
        if business:
            peer = _new_run(db, run.user_id, run.task_id, run.frozen, target="Net")
            peer.phase = "merged"
            add_document(db, peer, second["version_id"], business, formula_only=True)
        materialize(db, run, settings=client.app.state.settings, user_id=run.user_id)
        summary = coverage(db, run.run_id)
        if isolated:
            # F3 isolates the failing target. The business-only peer has no SQL binding.
            assert run.phase == "blocked" and "GRAIN_UNPROVEN" in run.blocker
            assert not run.proposal_id and summary["blocked"] and not summary["routed_statements"]
            assert not peer.blocker and coverage(db, peer.run_id)["destinations"] == {
                "unassigned": 1
            }
            return
        if business:
            for target in (run, peer):
                assert target.phase == "blocked" and target.proposal_id is None
                assert target.blocker_kind == "evidence"
                assert target.blocker_code == "AMBIGUOUS_SIBLING_OWNER"
                assert coverage(db, target.run_id)["blocked"]
            assert db.scalar(select(DistillationProposal)) is None
            return
        assert run.proposal_id and not summary["blocked"]
        pid = run.proposal_id
        db.commit()
    item = data(client.get(f"{REVIEW}/items/{pid}"))
    (model,) = [f["structured_doc"] for f in item["files"] if f["layer"] == "semantic"]
    metrics = model["datasets"][0]["metrics"]
    assert {m["nonportable_extensions"][0]["data"]["ref"] for m in metrics} == {
        stable_variant_metric_ref("统计", "合计", [f"category = '{v}'"]) for v in "AB"
    }
    assert data(decide(client, item))["status"] == "approved"


def test_failed_run_still_owns_filter_named_by_object(warehouse, sources):
    client, _, factory, _ = warehouse
    context = setup_release(warehouse, document=f"## WHERE 过滤条件\n{FILTER}\n")
    with factory() as db:
        run = merged_run(db, context)
        other = _new_run(db, run.user_id, run.task_id, run.frozen, target="另一指标")
        other.phase = "failed"
        for row in db.scalars(select(Evidence).filter_by(run_id=run.run_id)):
            (link,) = row.rules
            rule = Rule.model_validate(link["rule"])
            if rule.statement_type == "filter":
                rule = rule.model_copy(update={"object": other.target})
            row.rules = [
                dict(
                    link, rule=rule.model_dump(), fingerprint=semantic_fingerprint(rule),
                    physical_evidence=[],
                )
            ]
        materialize(db, run, settings=client.app.state.settings, user_id=run.user_id)
        assert run.phase == "blocked" and not run.proposal_id
        assert "FILTER_EVIDENCE_MISMATCH" in run.blocker_details["codes"]


@pytest.mark.parametrize("declared", [False, True])
def test_cross_section_receipts_materialize_with_pinned_grain(warehouse, sources, declared):
    client, gateway, factory, _ = warehouse
    formula = "SUM(o_price_gap_cny * c2u_bank_rate)"
    table = "- `dm.dm_air_order_item_metrics_d`"
    declaration = "物理粒度为 item_num"
    dimension = "| finished_time | ✅ | GROUP BY |"
    example = "| finished_time = '<time>' | 时间筛选(值仅示例) |"
    required = "| order_status = 'PAID' | 必须执行 |"
    document = f"""## 涉及表
{table}
## WHERE 过滤条件
| 条件 | 说明 |
| --- | --- |
{example}
{required}
## 维度可拆解性
{dimension}
## 物理粒度
{declaration}
## 涉及字段
| 字段 | 业务名称 |
| --- | --- |
| finished_time | 完成时间 |
| order_status | 状态 |
"""
    columns = ["item_num", "finished_time", "order_status", "o_price_gap_cny", "c2u_bank_rate"]
    gateway.tables_rows = [
        dict(
            gateway.tables_rows[0], table_id=1, database_name="dm",
            table_name="dm_air_order_item_metrics_d", column_name=name, seq_no=i,
            grain="item_num", partition_column_list="finished_time",
            data_type="DECIMAL(18,2)" if i > 3 else "VARCHAR",
        )
        for i, name in enumerate(columns, 1)
    ]
    frozen, user, version = _publish_release(warehouse, document, formula)
    with factory() as db:
        run = _new_run(db, user, "sections", frozen, target="美元价差")
        run.phase = "merged"
        extra = [
            ("definition", table, "rule"),
            ("filter", example, "rule"),
            ("filter", required, "rule"),
            ("definition", dimension, "rule"),
        ]
        if declared:
            extra.append(("definition", declaration, "rule"))
        add_document(db, run, version, formula, extra=extra)
        for row in db.scalars(select(Evidence).filter_by(run_id=run.run_id)):
            row.rules = [dict(link, physical_evidence=[]) for link in row.rules]
        materialize(db, run, settings=client.app.state.settings, user_id=user)
        assert run.proposal_id, run.blocker
        assert not coverage(db, run.run_id)["blocked"]
        pid = run.proposal_id
        proposal = db.get(DistillationProposal, pid)
        check_routes(db, proposal, [run])
        sibling = next(row for row in db.scalars(select(Evidence).filter_by(run_id=run.run_id))
                       if row.rules[0]["rule"]["assertion"] == table)
        with db.begin_nested() as tampered:
            sibling.anchor = dict(sibling.anchor, section_id="altered")
            db.flush()
            with pytest.raises(AppError) as error:
                check_routes(db, proposal, [run])
            assert error.value.code == "SYNTHESIS_UNRESOLVED"
            tampered.rollback()
        check_routes(db, proposal, [run])
        db.commit()
    item = data(client.get(f"{REVIEW}/items/{pid}"))
    docs = {f["file_path"]: f["structured_doc"] for f in item["files"]}
    assert any(path.endswith(".semantic_model.yaml") for path in docs) == declared
    with factory() as db:
        assets = analyze(
            db, db.get(Project, "proj_dw"), docs, frozen["b_snapshot_ref"],
            current_tree=False, include_yaml=False,
        )
        (metric,) = [a for a in assets.values() if a.kind in ("metric", "pending_metric")]
        assert metric.sql_eligible == declared
        if declared:
            assert metric.payload["required_filters"] == ["order_status = 'PAID'"]
            (model,) = [v for p, v in docs.items() if p.startswith("semantic_models/")]
            dataset = model["datasets"][0]
            assert dataset["metrics"][0]["expression"]["sql"] == formula
            assert {field["name"] for field in dataset["fields"]} == set(columns)
        else:
            assert "粒度" in metric.payload["pending_reason"]
    assert data(decide(client, item))["status"] == "approved"


def _structured_links(db, run, **changes):
    for row in db.scalars(select(Evidence).filter_by(run_id=run.run_id)):
        (link,) = row.rules
        rule = Rule.model_validate(link["rule"])
        rule = rule.model_copy(update=changes.get(rule.statement_type, {}))
        row.rules = [dict(link, rule=rule.model_dump(), fingerprint=semantic_fingerprint(rule),
                          physical_evidence=[])]


@pytest.mark.parametrize("phase", ["failed", "blocked"])
def test_reanalysis_keeps_original_task_owner(warehouse, sources, phase):
    client, _, factory, _ = warehouse
    context = setup_release(warehouse, document=f"## WHERE 过滤条件\n{FILTER}\n{FIELD_LABELS}")
    frozen, user, version = context
    with factory() as db:
        run = merged_run(db, context)
        other = _new_run(db, user, run.task_id, frozen, target="另一指标")
        other.phase = phase
        add_document(db, other, version, formula_only=True)
        _structured_links(db, run)
        materialize(db, run, settings=client.app.state.settings, user_id=user)
        assert run.proposal_id, run.blocker
        child = merged_run(db, context, task="new-analysis")
        child.proposal_id, child.revision = run.proposal_id, run.revision
        child.previous_id = run.run_id
        _structured_links(db, child, filter={"object": other.target})
        materialize(db, child, settings=client.app.state.settings, user_id=user)
        assert child.phase == "blocked"
        assert "FILTER_EVIDENCE_MISMATCH" in child.blocker_details["codes"]
        check_routes(db, db.get(DistillationProposal, run.proposal_id), [run])


@pytest.mark.parametrize("extra", [False, True])
def test_retry_only_excludes_each_verified_dropped_predicate(warehouse, sources, extra):
    client, _, factory, _ = warehouse
    second = "| Amount > 20 | 必须执行 |" if extra else ""
    context = setup_release(warehouse, document=f"## WHERE 过滤条件\n{FILTER}\n{second}\n")
    frozen, user, version = context
    with factory() as db:
        run = _new_run(db, user, "retry", frozen)
        run.phase = "merged"
        add_document(db, run, version, formula_only=True)
        _structured_links(db, run)
        other = _new_run(db, user, run.task_id, frozen, target="另一指标")
        other.phase = "merged"
        add_document(db, other, version)
        _structured_links(db, other, formula={"display_label": "hive.bad.ref"})
        if extra:
            row = next(row for row in db.scalars(select(Evidence).filter_by(run_id=other.run_id))
                       if row.rules[0]["rule"]["statement_type"] == "filter")
            row.anchor = dict(row.anchor, end_line=row.anchor["start_line"] + 1)
            row.fingerprint = evidence_fingerprint(row.anchor, FILTER + "\n" + second)
        materialize(db, run, settings=client.app.state.settings, user_id=user)
        assert other.phase == "blocked", other.blocker
        if extra:
            assert run.blocker_code == "FILTER_EVIDENCE_MISMATCH"
        else:
            assert run.proposal_id, run.blocker


@pytest.mark.parametrize("separate", [False, True])
def test_display_label_exception_survives_materialization_and_replay(warehouse, sources, separate):
    client, _, factory, _ = warehouse
    note = "排除特殊情况"
    if separate:
        task = stage(client, f"## 例外\n{note}\n", "proj_dw", "exception.md")
        other = confirm(client, client.app.state.settings, task)["version_id"]
    label = "汇总值"
    table, grain = f"来源表 {TABLE}", "物理粒度为 EventID"
    context = setup_release(warehouse, document=f"{table}\n{grain}\n{note}\n")
    frozen, user, version = context
    with factory() as db:
        run = _new_run(db, user, "alias", frozen)
        run.phase = "merged"
        add_document(db, run, version, extra=[("definition", table, "rule"),
                                             ("definition", grain, "rule")])
        _structured_links(db, run, formula={"display_label": label})
        peer = _new_run(db, user, run.task_id, frozen, target=label)
        peer.phase = "merged"
        add_document(db, peer, other if separate else version, formula="absent",
                     extra=[("exception", note, "rule")])
        _structured_links(db, peer)
        materialize(db, run, settings=client.app.state.settings, user_id=user)
        assert run.proposal_id and run.proposal_id == peer.proposal_id, (run.blocker, peer.blocker)
        proposal = db.get(DistillationProposal, run.proposal_id)
        check_routes(db, proposal, [run, peer])
        routes = [row.rules[0] for row in db.scalars(select(Evidence))]
        assert {r["destination"] for r in routes} == {"pending_metrics"}
        assert len({r["target_ref"] for r in routes}) == 1
        exception = next(r for r in routes if r["rule"]["statement_type"] == "exception")
        assert exception["unbound_variant"]["role"] == "exception"


def propose(warehouse, context, task="first", formula=FORMULA):
    client, _, factory, _ = warehouse
    with factory() as db:
        run = merged_run(db, context, task, formula)
        materialize(db, run, settings=client.app.state.settings, user_id=run.user_id)
        assert run.proposal_id, run.blocker
        assert not coverage(db, run.run_id)["blocked"]
        pid = run.proposal_id
        db.commit()
    return data(client.get(f"{REVIEW}/items/{pid}"))


@pytest.mark.parametrize("missing", [False, True])
@pytest.mark.parametrize("metadata", ["- 聚合: `SUM(...)`", "- 类型: `sum`\n- 聚合: `SUM(…)`"])
def test_shorthand_and_equivalent_wrappers_keep_independent_routes(
    warehouse, sources, missing, metadata
):
    client, _, factory, _ = warehouse
    table = "hive.demo.absent" if missing else TABLE
    wrapper = f"| 汇总方式 | `{FORMULA}` |"
    assignment = f"合计 = {FORMULA}"
    document = (
        f"{wrapper}\n{metadata}\n## 涉及表\n- {table}\n## 粒度\n- EventID\n"
        f"## WHERE 过滤条件\n{FILTER}\n"
    )
    frozen, user, version = setup_release(warehouse, document + FIELD_LABELS, assignment)
    with factory.begin() as db:
        run = _new_run(db, user, "group", frozen)
        run.phase = "merged"
        add_document(
            db,
            run,
            version,
            assignment,
            extra=[("formula", wrapper, "metric_candidate"), ("definition", metadata, "rule")],
        )
        materialize(db, run, settings=client.app.state.settings, user_id=user)
        stats = coverage(db, run.run_id)
        assert run.proposal_id and not stats["blocked"], run.blocker
        assert stats["required_statements"] == stats["routed_statements"] == 4
        assert stats["destinations"] == {("pending_metrics" if missing else "metric"): 4}
        pid = run.proposal_id
        proposal = db.get(DistillationProposal, pid)
        check_routes(db, proposal, [run])
        rows = list(db.scalars(select(Evidence).filter_by(run_id=run.run_id)))
        revision = db.scalar(select(DistillationRevision).filter_by(proposal_id=pid))
        anchors = json.loads(revision.evidence_items_json)
        assert len(anchors) == 4
        assert {a["start_line"] for a in anchors} == {r.anchor["start_line"] for r in rows}
        routes = [row.rules[0] for row in rows]
        assert len({r["target_ref"] for r in routes}) == 1
        assert len({r["fingerprint"] for r in routes}) == 4
        if missing:
            assert len({r["unbound_identity"] for r in routes}) == 4
            primary = next(r for r in routes if r["rule"]["assertion"] == assignment)
            assert all(
                r["unbound_variant"]["definition"]["formula_fingerprint"] == primary["fingerprint"]
                for r in routes
            )
        else:
            assert all(r["physical_identity"]["table_fqn"] == TABLE for r in routes)
        meta = next(row for row in rows if row.rules[0]["rule"]["assertion"] == metadata)
        original = meta.rules
        for key in ("asset_identity", "unbound_identity" if missing else "physical_identity"):
            meta.rules = [dict(original[0], **{key: "changed"})]
            with pytest.raises(AppError):
                check_routes(db, proposal, [run])
            meta.rules = original
        anchor = meta.anchor
        meta.anchor = dict(anchor, start_line=1)
        with pytest.raises(AppError):
            check_routes(db, proposal, [run])
        meta.anchor = anchor
    item = data(client.get(f"{REVIEW}/items/{pid}"))
    docs = {f["file_path"]: f["structured_doc"] for f in item["files"]}
    assert not list(validate_tree(docs, "warehouse"))
    assert "SUM(..." not in str(docs) and "SUM(…" not in str(docs)
    if missing:
        assert item["impact_summary"].get("topic_evidence")
        assert "等于「A」" in " ".join(
            f["structured_doc"]["markdown"] for f in item["files"] if f["file_path"].endswith(".md")
        )
    else:
        assert not any(path.startswith("ontology/") for path in docs)
        model = next(doc for path, doc in docs.items() if path.startswith("semantic_models/"))
        assert len(model["datasets"][0]["metrics"]) == 1
    assert data(decide(client, item))["status"] == "approved"


def test_reused_pending_metric_reviews_new_shorthand_evidence(warehouse, sources):
    client, _, factory, _ = warehouse
    shorthand = "- 聚合: `SUM(...)`"
    document = f"{shorthand}\n## 涉及表\n- hive.demo.absent\n## 粒度\n- EventID\n"
    frozen, user, version = setup_release(warehouse, document)
    for initial in (True, False):
        with factory.begin() as db:
            run = _new_run(db, user, str(initial), frozen)
            run.phase = "merged"
            add_document(
                db, run, version, formula_only=initial, extra=[("definition", shorthand, "rule")]
            )
            materialize(db, run, settings=client.app.state.settings, user_id=user)
            pid = run.proposal_id
            assert pid, run.blocker
            proposal = db.get(DistillationProposal, pid)
            check_routes(db, proposal, [run])
            rows = list(db.scalars(select(Evidence).filter_by(run_id=run.run_id)))
            assert {r.rules[0]["destination"] for r in rows} == {
                "pending_metrics" if initial else "reuse"
            }
            expected = {r.anchor["start_line"] for r in rows}
            if not initial:
                metadata = next(r for r in rows if r.rules[0]["rule"]["assertion"] == shorthand)
                original = metadata.anchor
                metadata.anchor = dict(original, start_line=1)
                with pytest.raises(AppError):
                    check_routes(db, proposal, [run])
                metadata.anchor = original
        item = data(client.get(f"{REVIEW}/items/{pid}"))
        assert not item["impact_summary"].get("topic_evidence")
        assert len(expected) == (1 if initial else 2)
        assert {s["start_line"] for s in item["evidence_items"]} == expected
        if initial:
            commit(client, item)
            frozen = freeze_sources(**publish(client, "proj_dw"))
        else:
            assert item["impact_summary"]["evidence_only"]
            assert data(decide(client, item))["commit_status"] == "evidence_only"


def test_unbound_supplement_has_its_own_source_and_requires_disclosure(warehouse, sources):
    client, _, factory, _ = warehouse
    row = "| Category = 'A' | 仅统计会员订单 |"
    document = SINGLE_TABLE + f"## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n{row}\n"
    context = setup_release(warehouse, document + FIELD_LABELS, "SUM(Amount)")
    item = propose(warehouse, context, formula="SUM(Amount)")
    (binding,) = item["impact_summary"]["topic_evidence"]
    (span,) = binding["source_evidence_refs"]
    (topic,) = [f["structured_doc"] for f in item["files"] if f["file_path"].endswith(".md")]
    assert "仅统计会员订单" in topic["markdown"]
    assert "Category" not in topic["markdown"] and "等于「A」" in topic["markdown"]
    with factory() as db:
        lines = db.get(ZoneADocumentVersion, context[2]).normalized_text.splitlines()
        assert span["start_line"] == span["end_line"] == lines.index(row) + 1
        assert {s["start_line"] for s in item["evidence_items"]} == {
            lines.index(row) + 1,
            lines.index("SUM(Amount)") + 1,
        }
        (formula,) = db.scalars(select(Evidence))
        assert not formula.rules[0]["paragraph"] and formula.rules[0]["unbound_identity"]
    assert decide(client, item, None).json()["code"] == "TOPIC_DISCLOSURE_REQUIRED"
    assert data(decide(client, item))["status"] == "approved"


def test_pending_reuse_checks_private_formula_without_a_topic(warehouse, sources):
    client, _, factory, _ = warehouse
    document = "## 涉及表\n- hive.demo.absent\n## 粒度\n- EventID\n"
    context = setup_release(warehouse, document, "SUM(Amount)")
    item = propose(warehouse, context, formula="SUM(Amount)")
    assert not item["impact_summary"].get("topic_evidence")
    commit(client, item)
    task = stage(
        client, f"\n统计范围。\nSUM(OtherAmount)\n{document}\n## 补充\n", "proj_dw", "other.md"
    )
    version = confirm(client, client.app.state.settings, task)["version_id"]
    frozen = freeze_sources(**publish(client, "proj_dw"))
    with factory.begin() as db:
        run = merged_run(db, (frozen, context[1], version), "changed", "SUM(OtherAmount)")
        materialize(db, run, settings=client.app.state.settings, user_id=run.user_id)
        assert not run.proposal_id and run.blocker_code == "METRIC_CONFLICT"


def test_materialize_native_candidate_and_manual_approval(warehouse, sources):
    context = setup_release(warehouse)
    item = propose(warehouse, context)
    assert item["status"] == "pending_review"
    docs = {f["file_path"]: f["structured_doc"] for f in item["files"]}
    assert len(docs) == 2, item["impact_summary"]
    assert not list(validate_tree(docs, "warehouse"))
    (model,) = [doc for path, doc in docs.items() if path.startswith("semantic_models/")]
    (topic,) = [doc for path, doc in docs.items() if path.startswith("knowledge/")]
    assert "category等于「A」" in topic["markdown"] and ">=90% fixed" in topic["markdown"]
    assert "DayKey" in topic["markdown"] and "仅作示例" in topic["markdown"]
    assert "<time>" not in topic["markdown"]
    binding, example = item["impact_summary"]["topic_evidence"]
    assert example["section_anchor"] == "p2"
    assert binding["knowledge_ref"] == topic["ref"]
    (span,) = binding["source_evidence_refs"]
    with warehouse[2]() as db:
        doc = db.get(ZoneADocumentVersion, context[2])
        line = doc.normalized_text.splitlines().index(FILTER) + 1
        assert span["start_line"] == span["end_line"] == line
        for row in db.scalars(select(Evidence)):
            assert bool(row.rules[0]["paragraph"]) == (row.anchor["start_line"] == line)
    (dataset,) = model["datasets"]
    assert dataset["source"] == TABLE
    assert dataset["nonportable_extensions"][0]["data"] == dict(schema_version=1, grain=["eventid"])
    expected = {v.lower(): v for v in ["EventID", "Amount", "Category", "DayKey"]}
    assert {f["name"]: f["expression"]["sql"] for f in dataset["fields"]} == expected
    assert {p["new_field"]: p["old_field"] for p in item["field_pairs"]} == expected
    (metric,) = dataset["metrics"]
    assert metric["expression"]["sql"] == FORMULA
    ext = metric["nonportable_extensions"][0]["data"]
    assert ext["schema_version"] == 1 and ext["required_filters"] == ["category = 'A'"]
    assert ext["knowledge_refs"][0]["ref"] == topic["ref"] and "supported_dimensions" not in ext
    with warehouse[2]() as db:
        assert db.scalar(select(ZoneCFile)) is None
        project = db.get(Project, "proj_dw")

        def eligible():
            return analyze(
                db,
                project,
                docs,
                context[0]["b_snapshot_ref"],
                current_tree=False,
                include_yaml=False,
            )[ext["ref"]].sql_eligible

        assert eligible()
        metric["expression"]["sql"] = FORMULA.replace("amount", "category")
        assert not eligible()
    assert data(decide(warehouse[0], item))["status"] == "approved"


@pytest.mark.parametrize(
    "code,document",
    [
        ("GRAIN_UNPROVEN", DOCUMENT.replace("- EventID", "按事件")),
        ("FILTER_REJECTED", DOCUMENT.replace("category = 'A' |", "category = 'A'; |")),
    ],
)
def test_blocked_sql_variant_is_reviewable_without_proposal(warehouse, sources, code, document):
    client = warehouse[0]
    detail = blocked_variant(warehouse, setup_release(warehouse, document))
    assert detail["blocker_code"] == code and code in detail["blocker_details"]["codes"]
    exposed = json.dumps([detail["blocker"], detail["blocker_details"]], ensure_ascii=False)
    for text in (FORMULA, "category =", "default scope", "absent", "start_line", "doc_id"):
        assert text not in exposed
    inbox = data(client.get(f"{REVIEW}/inbox", params={"source": "migration"}))
    (row,) = inbox["items"]
    assert row["work_kind"] == "migration" and row["work_id"] == detail["synthesis_run_id"]
    assert not row["proposal_id"]


def blocked_variant(warehouse, context, task="blocked"):
    client, _, factory, _ = warehouse
    with factory.begin() as db:
        run = merged_run(db, context, task)
        materialize(db, run, settings=client.app.state.settings, user_id=run.user_id)
        rid = run.run_id
        assert run.phase == "blocked" and not run.proposal_id
        assert db.scalar(select(DistillationProposal)) is None
        assert db.scalar(select(DistillationRevision)) is None
        assert db.scalar(select(ZoneCFile)) is None
    detail = data(client.get(f"{REVIEW}/synthesis-runs/{rid}"))
    assert detail["review_kind"] == detail["blocker_kind"] == "evidence"
    assert detail["available_actions"] == ["supplement", "keep", "reanalyze"]
    return detail


@pytest.mark.parametrize(
    "document",
    [
        DOCUMENT.replace("demo.events", "demo.absent") + FIELD_LABELS,
        DOCUMENT.replace("- `", "- demo.other\n- `") + FIELD_LABELS,
    ],
)
def test_metadata_missing_physical_binding_creates_pending_metric(warehouse, sources, document):
    context = setup_release(warehouse, document)
    item = propose(warehouse, context)
    assert item["files"]
    assert not item["impact_summary"].get("review_only_blocker")
    assert any(file["file_path"].startswith("ontology/") for file in item["files"])
    assert any(file["file_path"].startswith("knowledge/") for file in item["files"])


def test_metadata_missing_formula_column_creates_pending_metric(warehouse, sources):
    context = setup_release(
        warehouse,
        DOCUMENT.replace("category =", "absent =") + FIELD_LABELS.replace("Category", "absent"),
    )
    item = propose(warehouse, context)
    assert item["files"]
    assert not item["impact_summary"].get("review_only_blocker")


@pytest.mark.parametrize(
    "code,kind", [("FIELD_CONFLICT", "conflict"), ("TABLE_POLICY_DENIED", "authorization")]
)
def test_diagnostics_are_prioritized_per_target(code, kind):
    from semantica_agent.modules.distillation.sql_variant_admission import AdmissionBlocker
    from semantica_agent.modules.distillation.synthesis_draft import _block_target

    primary, peer = claim(), claim(target="其他")
    plan = NativePlan({}, [primary, peer], True)
    plan._block_claims(
        [primary],
        "metric",
        [AdmissionBlocker(code=item, message="private sql") for item in ("GRAIN_UNPROVEN", code)],
    )
    plan._block_claims([peer], "other", [AdmissionBlocker(code="FILTER_REJECTED", message="sql")])
    run = SimpleNamespace(target=primary.statement.target)
    _block_target(run, plan)
    assert run.blocker_details == {"codes": ["GRAIN_UNPROVEN", code]}
    assert run.blocker_code == code and run.blocker_kind == kind
    assert code in run.blocker and "private sql" not in run.blocker


def test_blocked_run_cannot_be_approved_or_committed(warehouse, sources):
    client = warehouse[0]
    context = setup_release(warehouse, DOCUMENT.replace("- EventID", "未知"))
    detail = blocked_variant(warehouse, context)
    rid = detail["synthesis_run_id"]
    assert detail["proposal_id"] is None
    approval = client.post(
        f"{REVIEW}/items/{rid}/decide", json=dict(action="approve", expected_revision=1)
    )
    assert approval.status_code == 404
    result = client.post(
        "/api/v1/knowledge/proj_dw/zone-c/commits", json=dict(proposal_id=rid, revision=1)
    )
    assert result.status_code == 409 and result.json()["code"] == "SEMANTIC_APPROVAL_REQUIRED"


def test_repeat_blocked_run_retains_safe_diagnostics(warehouse, sources):
    context = setup_release(warehouse, DOCUMENT.replace("category =", "unsafe = 'A'; AND absent ="))
    first = blocked_variant(warehouse, context)
    repeat = blocked_variant(warehouse, context, "repeat")
    assert first["synthesis_run_id"] != repeat["synthesis_run_id"]
    assert first["blocker_code"] == repeat["blocker_code"] == "FILTER_REJECTED"
    assert first["blocker_details"] == repeat["blocker_details"]
    for text in ("unsafe", "absent", FORMULA):
        assert text not in str(first["blocker_details"])


@pytest.mark.parametrize(
    "change", ["source", "field", "grain", "sql", "unit", "required_filters", "dataset"]
)
def test_edited_physical_identity_cannot_be_approved(warehouse, sources, change):
    client = warehouse[0]
    item = propose(warehouse, setup_release(warehouse))
    files = []
    for file in item["files"]:
        edit = dict(file_path=file["file_path"], operation=file["operation"])
        if file["layer"] == "semantic":
            edit["structured_doc"] = file["structured_doc"]
            dataset = edit["structured_doc"]["datasets"][0]
            if change == "source":
                dataset["source"] = "hive.demo.other"
            elif change == "field":
                field = next(f for f in dataset["fields"] if f["name"] == "category")
                field["expression"]["sql"] = "EventID"
            elif change == "grain":
                dataset["nonportable_extensions"][0]["data"]["grain"] = ["category"]
            elif change == "sql":
                dataset["metrics"][0]["expression"]["sql"] = "AVG(amount)"
            elif change == "dataset":
                from copy import deepcopy

                other = deepcopy(dataset)
                other["name"] = "other_events"
                other["metrics"] = [dataset["metrics"].pop(0)]
                edit["structured_doc"]["datasets"].append(other)
            else:
                ext = dataset["metrics"][0]["nonportable_extensions"][0]["data"]
                ext[change] = "万元" if change == "unit" else ["amount > 0"]
        else:
            edit["yaml_content"] = file["yaml_content"]
        files.append(edit)
    path = f"{REVIEW}/items/{item['proposal_id']}/draft"
    revised = data(client.patch(path, json=dict(expected_revision=1, files=files)))
    response = decide(client, revised)
    assert response.status_code == 409 and response.json()["code"] == "SYNTHESIS_UNRESOLVED", (
        response.text
    )
    assert not data(client.get(path.removesuffix("/draft")))["decisions"]


@pytest.mark.parametrize(
    "change",
    ["threshold", "operator", "delete", "owner", "source", "mandatory", "title", "heading"],
)
def test_edited_filter_facts_require_new_verification(warehouse, sources, change):
    from copy import deepcopy

    from semantica_agent.modules.semantics.topics import parse_topic

    client = warehouse[0]
    item = propose(warehouse, setup_release(warehouse, CRV_DOCUMENT))
    files = []
    bindings = []
    evidence = item["impact_summary"]["topic_evidence"]
    assert len(evidence) == 4
    for file in item["files"]:
        path = file["file_path"]
        edit = dict(file_path=path, operation=file["operation"])
        files.append(edit)
        if file["layer"] == "semantic":
            edit["structured_doc"] = file["structured_doc"]
            metrics = edit["structured_doc"]["datasets"][0]["metrics"]
            ext = metrics[0]["nonportable_extensions"][0]["data"]
            if change == "mandatory":
                ext["required_filters"].append("amount > 10")
            if change == "owner":
                other = deepcopy(metrics[0])
                other.update(name="other", display_name="另一指标")
                other["nonportable_extensions"][0]["data"]["ref"] = (
                    ext["ref"].split("__")[0] + "__other"
                )
                metrics.append(other)
                ext["knowledge_refs"][0]["ref"] = (
                    ext["knowledge_refs"][0]["ref"].split("__")[0] + "__other"
                )
            continue
        body = file["yaml_content"]
        if change == "title":
            body = re.sub(r"^# .*", "# 另一指标", body)
        elif change == "heading":
            body = body.replace("\n\n", "\n\n## 以下各项必须同时生效\n\n", 1)
        elif change == "threshold":
            body = body.replace(" 10", " 15")
        elif change == "operator":
            body = body.replace("严格大于 10（不包含等于 10）", "大于等于 10")
        elif change == "delete":
            body = "\n\n".join(p for p in body.split("\n\n") if "严格大于 10" not in p)
        elif change == "owner":
            path = path.rsplit("/", 1)[0] + "/other.md"
            body = body.replace("# 合计", "# 另一指标")
            files.append(dict(file_path=path, operation="create", yaml_content=body))
        edit["yaml_content"] = file["yaml_content"] if change == "owner" else body
        doc = parse_topic(path, body)
        for i, section in enumerate(doc["sections"]):
            index = (
                i + 1 if (change == "source" and i == 1) or (change == "delete" and i >= 1) else i
            )
            span = evidence[index]["source_evidence_refs"][0]
            bindings.append(
                dict(
                    knowledge_ref=doc["ref"],
                    section_anchor=section["section_anchor"],
                    content_sha256=section["content_sha256"],
                    source_evidence_refs=[
                        {k: span[k] for k in ("doc_id", "version_id", "start_line", "end_line")}
                    ],
                )
            )
    url = f"{REVIEW}/items/{item['proposal_id']}"
    revised = data(
        client.patch(
            url + "/draft", json=dict(expected_revision=1, files=files, topic_bindings=bindings)
        )
    )
    assert revised["current_revision"] == 2
    response = decide(client, revised)
    assert response.status_code == 409 and response.json()["code"] == "SYNTHESIS_UNRESOLVED", (
        response.text
    )
    assert not data(client.get(url))["decisions"]
    with warehouse[2]() as db:
        proposal = db.get(DistillationProposal, item["proposal_id"])
        assert not proposal.commit_job_id and not proposal.commit_status


def test_unchanged_variant_rechecks_pinned_eligibility(warehouse, sources):
    context = setup_release(warehouse)
    item = propose(warehouse, context)
    with warehouse[2]() as db:
        proposal = db.get(DistillationProposal, item["proposal_id"])
        runs = list(db.scalars(select(Run).filter_by(proposal_id=proposal.proposal_id)))
        check_routes(db, proposal, runs)
        table = db.scalar(
            select(ZoneBTableSnapshot).filter_by(
                table_fqn=TABLE, batch_id=context[0]["b_snapshot_ref"]
            )
        )
        table.query_policy = "metadata_only"
        db.flush()
        with pytest.raises(AppError) as blocked:
            check_routes(db, proposal, runs)
        assert blocked.value.code == "SYNTHESIS_UNRESOLVED"


def test_override_uses_logical_fields_and_deduplicates_rewritten_filters():
    parent = claim()
    peer = claim("filter", FILTER)
    evidence = SqlVariantEvidence(
        domain="统计",
        metric_name="合计",
        formula=FORMULA,
        source_table=TABLE,
        required_filters=["category = 'A'", "demo.events.Category='A'"],
        dimension_columns=["Category"],
        grain_columns=["EventID"],
        logical_field_map={"Category": "kind", "Amount": "total", "DayKey": "ds"},
        explanatory_notes=["default scope >=90% fixed"],
    )
    plan = NativePlan(
        {}, [parent, peer], True, zone_b_catalog=pinned(), sql_variant_evidence={"合计": evidence}
    )
    plan.build()
    assert parent.ref == peer.ref == stable_variant_metric_ref("统计", "合计", ["kind = 'A'"])
    assert not list(validate_tree(plan.docs, "warehouse"))
    (model,) = [doc for path, doc in plan.docs.items() if path.startswith("semantic_models/")]
    (dataset,) = model["datasets"]
    (metric,) = dataset["metrics"]
    assert metric["expression"]["sql"] == "SUM(CASE WHEN kind IN ('A') THEN total ELSE 0 END)"
    assert metric["nonportable_extensions"][0]["data"]["required_filters"] == ["kind = 'A'"]
    assert {p["old_field"]: p["new_field"] for p in plan.field_pairs}["DayKey"] == "ds"


def test_invalid_partition_metadata_is_not_an_empty_partition_list():
    with pytest.raises(ValueError):
        PinnedZoneBCatalog.from_tables(
            [dict(table_fqn=TABLE, columns=["Amount"], partition_columns_json="[")],
            b_snapshot_ref="snapshot",
        )


@pytest.mark.parametrize(
    "restriction",
    [
        dict(conditions=["仅计入有效订单"]),
        dict(exceptions=["不含赠品"]),
        dict(effective_from="2026-01-01"),
        dict(effective_to="2026-12-31"),
        dict(precision="两位小数"),
    ],
)
def test_uncompiled_restrictions_require_pending_metric(restriction):
    parent = claim()
    parent.statement = parent.statement.model_copy(update=restriction)
    plan = _pinned_document_plan({}, [parent], DOCUMENT + FIELD_LABELS)
    assert plan.build() and parent.destination == "pending_metrics"
    assert not plan.review_blockers and not plan.physical
    assert bool(plan.assets[parent.ref].payload.get("knowledge_refs")) == bool(
        {"conditions", "exceptions"} & restriction.keys()
    )


SINGLE_TABLE = f"## 涉及表\n- {TABLE}\n## 粒度\n- EventID\n"


def _metric_claim(kind="formula", text=FORMULA, **fields):
    item = claim(kind, text)
    item.statement = item.statement.model_copy(update={"object": item.statement.target, **fields})
    return item


@pytest.mark.parametrize("method", ["SUM", "AVG", "MIN", "MAX", "COUNT"])
def test_aggregate_shorthand_reuses_verified_metric(method):
    formula = _metric_claim(text=f"{method}(Amount)")
    meta = _metric_claim(
        "definition", f"- 类型：`{method.lower()}`\n- 聚合：`{method}(...)`", unit="不适用"
    )
    docs = {}
    for expected in ("metric", "reuse"):
        plan = _pinned_document_plan(docs, [meta, formula], SINGLE_TABLE)
        plan.build()
        assert meta.destination == formula.destination == expected
        assert meta.ref == formula.ref and meta.ref
        docs = plan.docs


@pytest.mark.parametrize(
    "change",
    [
        "missing",
        "ambiguous",
        "version_id",
        "project_id",
        "doc_id",
        "method",
        "ratio",
        "unit",
        "precision",
        "grain",
        "conditions",
        "exceptions",
        "effective_from",
        "object",
        "applicable_scope",
        "business_domain",
        "unsupported",
    ],
)
def test_aggregate_shorthand_requires_unique_document_formula(change):
    meta = _metric_claim("definition", "- 聚合: `SUM(...)`")
    owner = _metric_claim()
    claims = [meta, owner]
    if change == "missing":
        claims.pop()
    elif change == "ambiguous":
        claims.append(_metric_claim(text="SUM(Amount)"))
    elif change in ("project_id", "doc_id", "version_id"):
        meta.sources.append(SimpleNamespace(anchor={**meta.sources[0].anchor, change: "other"}))
    elif change in ("method", "ratio", "unsupported"):
        text = {
            "method": "AVG(Amount)",
            "ratio": "SUM(Amount) / SUM(EventID)",
            "unsupported": "SUM(CASE WHEN EventID = 1 THEN Amount ELSE DayKey END)",
        }[change]
        claims[1] = _metric_claim(text=text)
    else:
        value = ["额外限制"] if change in ("conditions", "exceptions") else "不同"
        meta.statement = meta.statement.model_copy(update={change: value})
    plan = _pinned_document_plan({}, claims, SINGLE_TABLE)
    if change == "unsupported":
        assert plan.build() and not plan.physical
        assert {c.destination for c in claims} == {"pending_metrics"}
        return
    assert plan.build() == []
    assert plan.review_blockers and not plan.docs and not plan.bindings
    assert {c.destination for c in claims} == {"review_blocker"}


@pytest.mark.parametrize(
    "text",
    [
        "- 类型: `avg`\n- 聚合: `SUM(...)`",
        "- 聚合: SUM(...)",
        "- 聚合: `SUM(...)` 附加",
        "- 聚合: `SUM(Amount)`",
        "- 聚合: `SUM(...)`\n禁止重复",
        "- 聚合: `SUM(..)`",
    ],
)
def test_malformed_aggregate_shorthand_never_becomes_business_text(text):
    meta = _metric_claim("definition", text)
    plan = _pinned_document_plan({}, [meta, _metric_claim()], SINGLE_TABLE)
    assert plan.build() == [] and meta.destination == "review_blocker"


@pytest.mark.parametrize("key", ["数据范围", "数据快照"])
def test_property_display_preserves_verbatim_claim_and_qualifiers(key):
    text = f"{key} = 仅限合成事件"
    item = _metric_claim(
        "definition", text, object=key, conditions=["仅限合成事件"], exceptions=["排除空值"]
    )
    plan = NativePlan({}, [item], True)
    plan.build()
    assert not list(validate_tree(plan.docs, "warehouse"))
    (ontology,) = plan.docs.values()
    (entry,) = ontology["annotations"]["semantica"]["rules"]
    assert entry["description"] == f"{key}：仅限合成事件"
    assert item.statement.assertion == text and entry["conditions"] == item.statement.conditions
    assert entry["exceptions"] == item.statement.exceptions
    NativePlan(plan.docs, [item], True).build()
    assert item.destination == "reuse"


@pytest.mark.parametrize(
    "kind,text",
    [
        ("filter", "col_x = 1"),
        ("definition", "数据范围 = col_x = 1"),
        ("definition", "数据范围 = SUM(col_x)"),
    ],
)
def test_unowned_sql_is_an_explicit_blocker(kind, text):
    item = _metric_claim(kind, text, object="数据范围")
    plan = NativePlan({}, [item], True)
    assert plan.build() == [] and plan.review_blockers
    assert item.destination == "review_blocker" and not plan.docs


@pytest.mark.parametrize("note,example", [("必须执行", False), ("", False), ("值仅示例", True)])
def test_time_function_requires_explicit_example_note(note, example):
    predicate = "DayKey <= STR_TO_TIME('<time>', '%Y-%m-%d %H:%M:%S')"
    document = (
        SINGLE_TABLE + f"## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n| {predicate} | {note} |"
    )
    ev, _ = extract_sql_variant_evidence(claim(), [], document)
    assert ev.required_filters == ([] if example else [predicate])


_SHARED_SQL_FRAGMENTS = (
    "zx ≥ 1",
    "zx ≤ 1",
    "zx ≠ 0",
    "zx % 2",
    "zx % -2",
    "zx % - 2",
    "zx % - -2",
    "`zx` % - 2",
    "zx * `price`",
    "zx * `unit price`",
    'zx / "tax"',
    "2%zx",
    "zx DIV 2",
    "zx / .5",
    "zx + -1",
    "zx − .25",
    "来源表 hive . demo . events",
    "来源表 hive .demo",
    "来源表 hive. demo",
    "`hive`.`demo`",
    '来源表 "hive"."demo"."events"',
)


@pytest.mark.parametrize(
    "predicate",
    [
        "zx LIKE 'Q%'",
        "zx ILIKE 'q%'",
        "zx BETWEEN 1 AND 4",
        "zx IS NULL",
        "zx IS NOT NULL",
        "zx IN (1,2)",
        *_SHARED_SQL_FRAGMENTS,
    ],
)
@pytest.mark.parametrize("kind", ["filter", "definition", "process"])
@pytest.mark.parametrize("source_path", ["", " zone-a/readme"], ids=["grounded", "private"])
def test_business_topics_preserve_physical_predicates_but_block_source_paths(
    predicate, kind, source_path
):
    predicate += source_path
    docs = _mapped_docs()
    item = claim("filter", predicate, target="分类")
    item.statement = item.statement.model_copy(
        update=dict(business_domain="demo", statement_type=kind)
    )
    flow = Claim(
        Narrative(
            target="流程", statement_type="process", assertion="按分类汇总", business_domain="demo"
        ),
        item.sources,
    )
    if kind == "process":
        item.statement = flow.statement.model_copy(update={"assertion": predicate})
    plan = NativePlan(docs, [item, flow], True)
    if not source_path:
        assert plan.build() and not plan.review_blockers
        assert flow.paragraph and plan.bindings
        (markdown,) = [d["markdown"] for path, d in plan.docs.items() if path.endswith(".md")]
        if kind == "process":
            assert item.paragraph and predicate in markdown.splitlines()
        else:
            assert not item.paragraph and predicate not in markdown.splitlines()
            if kind == "definition":
                assert item.destination == "conflict" and item.other
                assert (
                    plan.docs["ontology/demo.ontology.yaml"] == docs["ontology/demo.ontology.yaml"]
                )
            else:
                assert item.destination == "rule"
                assert predicate in str(plan.docs["ontology/demo.ontology.yaml"])
        return
    assert plan.build() == [] and plan.review_blockers
    assert item.destination == "review_blocker" and not item.paragraph
    assert plan.docs == docs and not plan.bindings


@pytest.mark.parametrize(
    "note",
    [
        "SUM(Amount)",
        "按 zx LIKE 'Q%' 筛选",
        "zx IS NULL",
        "zx BETWEEN 1 AND 4",
        "LOWER(Category)",
        "SUM(...)",
        *_SHARED_SQL_FRAGMENTS,
    ],
)
@pytest.mark.parametrize("sibling", [False, True])
def test_sql_notes_block_before_publication(note, sibling):
    row = f"| Category = 'A' | {note} |"
    document = SINGLE_TABLE + "## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n"
    claims = [_metric_claim()]
    if sibling:
        claims.append(claim("filter", row, line=8))
    else:
        document += row
    plan = _pinned_document_plan({}, claims, document)
    assert plan.build() == [] and plan.review_blockers
    assert {c.destination for c in claims} == {"review_blocker"}
    assert not plan.docs and not plan.bindings


@pytest.mark.parametrize(
    "header",
    [
        "条件 | 说明",
        "条件 | 类型",
        "筛选条件 | 类型",
        "condition | type",
        "filter | type",
        "condition | kind",
        "filter | kind",
    ],
)
def test_approved_filter_headers_preserve_exploratory_and_time_labels(header):
    time = "DayKey <= STR_TO_TIME('<time>', '%Y-%m-%d %H:%M:%S')"
    document = (
        SINGLE_TABLE + f"## WHERE 过滤条件\n| {header} |\n|---|---|\n"
        f"| Category = 'A' | 业务筛选(不固定) |\n| {time} | 时间筛选(值仅示例) |\n"
    )
    ev, _ = extract_sql_variant_evidence(claim(), [], document)
    assert ev.required_filters == []
    assert ev.explanatory_notes == ["业务筛选(不固定)"]
    mandatory, _ = extract_sql_variant_evidence(
        claim(), [], document.replace("时间筛选(值仅示例)", "必须执行")
    )
    assert mandatory.required_filters == [time]


@pytest.mark.parametrize("component", ["object", "target", "applicable_scope"])
@pytest.mark.parametrize("missing", [False, True])
@pytest.mark.parametrize("source_path", ["", " zone-a/readme"], ids=["grounded", "private"])
def test_variant_descriptions_preserve_sql_but_block_source_paths(component, missing, source_path):
    label = "范围 zx IS NOT NULL" + source_path
    item = _metric_claim(**{component: label})
    document = SINGLE_TABLE.replace(TABLE, "hive.demo.absent") if missing else SINGLE_TABLE
    plan = _pinned_document_plan({}, [item], document)
    if not source_path:
        assert plan.build() and not plan.review_blockers
        assert item.destination == ("pending_metrics" if missing else "metric")
        assert label in json.dumps(plan.docs, ensure_ascii=False)
        assert any(path.startswith("semantic_models/") for path in plan.docs) != missing
        return
    assert plan.build() == [] and plan.review_blockers
    assert item.destination == "review_blocker" and not plan.docs


def test_shorthand_cannot_be_published_as_a_filter_note():
    document = (
        SINGLE_TABLE
        + "## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n| Category = 'A' | `SUM(...)` |"
    )
    plan = _pinned_document_plan({}, [_metric_claim()], document)
    assert plan.build() == [] and plan.review_blockers and not plan.docs


def test_wrappers_with_distinct_document_filters_keep_separate_owners():
    claims = []
    texts = {}
    for doc in ("a", "b"):
        texts[doc, "v1"] = DOCUMENT.replace("'A'", f"'{doc}'")
        for item in (
            _metric_claim(text=f"| 聚合方式 | {FORMULA} |", formula=FORMULA),
            _metric_claim(text=f"合计 = {FORMULA}"),
            _metric_claim("definition", "- 聚合: `SUM(...)`"),
        ):
            item.sources[0].anchor["doc_id"] = doc
            claims.append(item)
    plan = NativePlan({}, claims, True, zone_b_catalog=pinned(), document_texts=texts)
    plan.build()
    assert len(plan.sql_variant_refs) == 2
    assert (
        claims[0].ref
        == claims[1].ref
        == claims[2].ref
        != claims[3].ref
        == claims[4].ref
        == claims[5].ref
    )


def test_equivalence_is_limited_to_exact_wrapper_and_context():
    from semantica_agent.modules.distillation.sql_variant_plan import equivalent_formula_surfaces

    rhs = "SUM(col_x)"
    left = _metric_claim(text=rhs).statement
    for wrapper in (
        rhs,
        f"`{rhs}`",
        f"合计 = {rhs}",
        f"`合计 = {rhs}`",
        *(
            f"| {name} | {value} |"
            for name in ("汇总方式", "聚合方式")
            for value in (rhs, f"`{rhs}`")
        ),
    ):
        right = left.model_copy(update={"assertion": wrapper, "formula": f"合计 = {rhs}"})
        assert equivalent_formula_surfaces(left, right) and equivalent_formula_surfaces(right, left)
    for wrapper in (
        f"其他 = {rhs}",
        f"{rhs}，仅限样例",
        f"| 汇总方式 | {rhs} | 限制 |",
        f"| 汇总方式 | 合计 = {rhs} |",
        f"`{rhs}",
        "sum(col_x)",
    ):
        assert not equivalent_formula_surfaces(left, left.model_copy(update={"assertion": wrapper}))
    for field in (
        "unit",
        "grain",
        "precision",
        "effective_to",
        "applicable_scope",
        "object",
        "business_domain",
        "target",
    ):
        assert not equivalent_formula_surfaces(left, left.model_copy(update={field: "其他"}))
    for field in ("conditions", "exceptions"):
        restricted = left.model_copy(update={field: ["限制"]})
        assert not equivalent_formula_surfaces(restricted, restricted)


def test_sibling_anchor_precedes_document_order_and_controls_exploratory_rows():
    value = "category = 'A'"
    first = VariantRow(2, [value, "固定"], predicate=value, filter_kind="required")
    sample = VariantRow(3, [value, "示例"], predicate=value, filter_kind="example")
    note = VariantRow(4, ["说明"], notes=[value])
    group = [SimpleNamespace(claim=claim(target=t)) for t in ("Sales", "Refunds")]
    for rows in ([first, sample, note], [note, sample, first]):
        for line, text, expected in (
            (2, value, first),
            (3, value, sample),
            (4, value, note),
            (5, value, first),
            (5, f"| {value} | 示例 |", sample),
        ):
            peer = claim("filter", text, target="SALES", line=line)
            ((_, match, owners),) = variant_siblings([peer], group, {"sales", "refunds"}, rows)
            assert match is expected and owners == [group[0]]
        peer = claim("filter", value, target="Sales")
        peer.sources = [claim(line=line).sources[0] for line in (2, 3, 4)]
        peer.statement = peer.statement.model_copy(update={"object": "Refunds"})
        ((_, match, owners),) = variant_siblings([peer], group, {"sales", "refunds"}, rows)
        assert match is rows[0] and owners == group


def test_filter_and_dimension_are_owned_by_one_target_only():
    a, b = claim(target="Sales"), claim(target="Refunds")
    sibling = claim("filter", FILTER, target="Refunds")
    dimension = claim("definition", DIMENSION, target="事件")
    dimension.statement = dimension.statement.model_copy(update={"object": "Sales"})
    prose = claim("filter", "仅计入有效订单", target="Sales")
    ev, peers = extract_sql_variant_evidence(a, [a, b, sibling, prose], SINGLE_TABLE)
    assert not peers and not ev.required_filters
    plan = _pinned_document_plan(
        {},
        [b, a, sibling, dimension],
        SINGLE_TABLE + "## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n" + FILTER,
    )
    plan.build()
    assert a.ref == dimension.ref == stable_variant_metric_ref("统计", "Sales")
    assert b.ref == sibling.ref == stable_variant_metric_ref("统计", "Refunds", ["category = 'A'"])


@pytest.mark.parametrize("kind,text", [("filter", FILTER), ("boundary", DIMENSION)])
def test_ambiguous_sibling_blocks_all_competing_formulas(kind, text):
    group = [claim(target="Sales"), claim(target="Refunds"), claim(kind, text)]
    plan = _pinned_document_plan({}, group, SINGLE_TABLE)
    assert plan.build() == []
    assert {c.destination for c in group} == {"review_blocker"}
    assert [b["code"] for b in plan.review_blockers] == ["AMBIGUOUS_SIBLING_OWNER"] * 2


def test_business_dependencies_and_scenario_use_new_sql_variant():
    sales = claim(target="Sales")
    refunds = claim(target="Refunds", text="Refunds = Returns + Discounts")
    net = claim(target="Net", text="Net = Sales - Refunds")
    owner = claim("definition", "订单是已提交的购买请求", target="订单")
    scenario = Claim(
        Narrative(
            target="经营",
            statement_type="scenario",
            assertion="销售和净额",
            business_domain="统计",
            metric_names=["Sales", "Net"],
        )
    )
    plan = _pinned_document_plan({}, [net, sales, refunds, scenario, owner], SINGLE_TABLE)
    plan.build()
    assert not list(validate_tree(plan.docs, "warehouse"))
    (root,) = [
        doc["annotations"]["semantica"]
        for path, doc in plan.docs.items()
        if path.startswith("ontology/")
    ]
    pending = next(m for m in root["pending_metrics"] if m["ref"] == net.ref)
    assert set(pending["depends_on_metrics"]) == {sales.ref, refunds.ref}
    assert root["scenarios"][0]["metric_groups"][0]["metrics"] == [sales.ref, net.ref]


def test_headers_control_predicates_notes_dimensions_and_grain():
    document = """## 涉及字段
| 表 | 字段 |
|---|---|
| demo.events | Amount |
## WHERE 过滤条件
| 说明 |
|---|
| 仅限文字说明 |
| 备注 | WHERE 条件 |
|---|---|
| 默认范围(见示例说明) | category = 'A' |
| (示例) | category = 'B' |
| 参考 | DayKey = '<date>' |
## 维度可拆解性
| 可拆解 | 方式 | 维度 |
|---|---|---|
| ✅ | GROUP BY | category |
## 物理粒度
| 字段 |
|---|
| EventID |"""
    ev, _ = extract_sql_variant_evidence(claim(), [], document)
    assert ev.source_tables == ["demo.events"]
    assert ev.required_filters == ["category = 'A'"]
    assert ev.explanatory_notes == ["仅限文字说明", "默认范围(见示例说明)"]
    assert ev.grain_columns == ["EventID"] and ev.dimension_columns == ["category"]
    assert prove_sql_variant(ev, pinned()).is_admitted


def test_explicit_invalid_grain_overrides_rule_grain():
    parent = claim()
    parent.statement = parent.statement.model_copy(update={"grain": "EventID"})
    ev, _ = extract_sql_variant_evidence(parent, [], DOCUMENT.replace("- EventID", "按事件"))
    assert not ev.grain_columns
    assert prove_sql_variant(ev, pinned()).blockers[0].code == "GRAIN_UNPROVEN"


def test_physical_source_retains_pinned_case():
    name = "Hive.Demo.Events"
    plan = NativePlan(
        {}, [claim()], True, zone_b_catalog=pinned(name), document_texts={("a", "v1"): SINGLE_TABLE}
    )
    plan.build()
    (model,) = plan.docs.values()
    assert model["datasets"][0]["source"] == name


def test_note_without_verified_span_stays_in_metric_description():
    evidence, _ = extract_sql_variant_evidence(claim(), [], DOCUMENT)
    plan = NativePlan(
        {}, [claim()], True, zone_b_catalog=pinned(), sql_variant_evidence={"合计": evidence}
    )
    plan.build()
    assert not plan.bindings and not any(p.startswith("knowledge/") for p in plan.docs)
    (model,) = plan.docs.values()
    assert "default scope" in model["datasets"][0]["metrics"][0]["description"]


@pytest.mark.parametrize("rebind", [False, True])
def test_document_note_uses_its_own_line_without_filter_claim(warehouse, sources, rebind):
    note = "| | 按业务范围汇总 |"
    context = setup_release(warehouse, DOCUMENT.replace(FILTER, note))
    item = propose(warehouse, context)
    (span,) = item["impact_summary"]["topic_evidence"][0]["source_evidence_refs"]
    with warehouse[2]() as db:
        doc = db.get(ZoneADocumentVersion, context[2])
        assert (
            span["start_line"]
            == span["end_line"]
            == doc.normalized_text.splitlines().index(note) + 1
        )
        assert not any(row.rules[0]["paragraph"] for row in db.scalars(select(Evidence)))
        formula_line = doc.normalized_text.splitlines().index(FORMULA) + 1
    client = warehouse[0]
    if rebind:
        topic = item["impact_summary"]["topic_evidence"][0]
        binding = {key: topic[key] for key in ("knowledge_ref", "section_anchor", "content_sha256")}
        binding["source_evidence_refs"] = [
            dict(
                doc_id=doc.doc_id,
                version_id=context[2],
                start_line=formula_line,
                end_line=formula_line,
            )
        ]
        path = f"{REVIEW}/items/{item['proposal_id']}/draft"
        revised = data(client.patch(path, json=dict(expected_revision=1, topic_bindings=[binding])))
        response = decide(client, revised)
        assert response.status_code == 409 and response.json()["code"] == "SYNTHESIS_UNRESOLVED"
    else:
        assert data(decide(client, item))["status"] == "approved"


@pytest.mark.parametrize("sibling", ["| 默认范围 >=90% |", "默认范围 >=90%"])
def test_note_only_header_is_respected_for_filter_claims(sibling):
    document = SINGLE_TABLE + "## WHERE 过滤条件\n| 说明 |\n|---|\n| 默认范围 >=90% |"
    peer = claim("filter", sibling, line=8)
    ev, peers = extract_sql_variant_evidence(claim(), [peer], document)
    assert peers == [peer]
    assert not ev.required_filters and ev.explanatory_notes == ["默认范围 >=90%"]


@pytest.mark.parametrize(
    "label", ["default scope >=90% fixed", "业务默认筛选(≥90%固定)", "必须筛选"]
)
def test_filter_label_without_condition_blocks_execution(label):
    plan = _pinned_document_plan({}, [claim()], DOCUMENT.replace(FILTER, f"|| {label} |"))
    assert not plan.build() and not plan.physical and not plan.docs
    assert label in plan.review_blockers[0]["message"]
    assert "未找到对应的筛选对象和取值" in plan.claims[0].reason


def test_extraction_needs_declared_table_and_strict_grain():
    parent = claim()
    sibling = claim("filter", FILTER)
    dimension = claim("boundary", DIMENSION)
    peers = [sibling, dimension, claim("filter", "category = 'B'", doc="other")]
    assert extract_sql_variant_evidence(parent, peers) is None
    parent.statement = parent.statement.model_copy(update={"grain": "per event"})
    ev, absorbed = extract_sql_variant_evidence(
        parent, peers, "## 涉及字段\n| Amount | demo.events |"
    )
    assert ev.source_tables == ["demo.events"] and not ev.grain_columns
    assert absorbed == [sibling, dimension]
    assert ev.required_filters == ["category = 'A'"]
    assert ev.explanatory_notes == ["default scope >=90% fixed"]
    assert ev.dimension_columns == ["category"]
    qualified = claim(text="合计=SUM(demo.events.amount)")
    qualified.statement = qualified.statement.model_copy(update={"grain": "EventID, DayKey"})
    ev, _ = extract_sql_variant_evidence(qualified, [])
    assert ev.source_tables == ["demo.events"] and ev.grain_columns == ["EventID", "DayKey"]


def existing_model():
    fields = [
        dict(name=name.lower(), expression=dict(sql=name))
        for name in ("EventID", "Amount", "Category", "DayKey")
    ]
    ds = dict(
        name="events",
        source=TABLE,
        fields=fields,
        nonportable_extensions=[
            dict(vendor_name="SEMANTICA", data=dict(schema_version=1, grain=["eventid"]))
        ],
    )
    return dict(version="0.3.0.dev0", name="demo", datasets=[ds])


def _mapped_docs():
    model = existing_model()
    ref = "concept:demo__category"
    ontology = dict(
        version="0.3.0.dev0",
        name="demo",
        ontology=[
            dict(
                concept="Category",
                type="ValueType",
                extends=["String"],
                description="事件分类",
                annotations=dict(semantica=dict(schema_version=1, ref=ref, display_name="分类")),
            )
        ],
    )
    mapping = dict(
        version="0.3.0.dev0",
        name="demo",
        ontology_ref=dict(name="demo"),
        semantic_model_ref=dict(name="demo"),
        concept_mappings=[
            dict(concept="Category", object_mappings=[dict(expression="events.category")])
        ],
        nonportable_extensions=[
            dict(
                vendor_name="SEMANTICA",
                data=dict(
                    schema_version=1,
                    bindings=[
                        dict(
                            ref="binding:demo__category",
                            concept_ref=ref,
                            fields=["events.category"],
                        )
                    ],
                ),
            )
        ],
    )
    docs = {
        "semantic_models/demo.semantic_model.yaml": model,
        "ontology/demo.ontology.yaml": ontology,
        "mappings/demo.mapping.yaml": mapping,
    }
    return docs


def test_equivalent_wrappers_keep_uncompiled_precision_pending():
    docs = _mapped_docs()
    fields = dict(business_domain="demo", precision="整数", grain="eventid")
    wrapper = _metric_claim(text="| 聚合方式 | `SUM(amount)` |", formula="SUM(amount)", **fields)
    assignment = _metric_claim(text="合计 = SUM(amount)", **fields)
    plan = NativePlan(docs, [wrapper, assignment], True)
    plan.build()
    assert wrapper.destination == assignment.destination == "pending_metrics"
    assert wrapper.ref == assignment.ref and wrapper.ref
    assert not plan.physical and not plan.bindings
    assert "整数" in plan.assets[wrapper.ref].payload["scope"]
    assert (
        plan.docs["semantic_models/demo.semantic_model.yaml"]
        == docs["semantic_models/demo.semantic_model.yaml"]
    )
    assert not list(validate_tree(plan.docs, "warehouse"))


def test_cross_document_assignments_share_pending_precision_obligation():
    fields = dict(business_domain="demo", precision="整数", grain="eventid")
    first = _metric_claim(text="合计=SUM(amount)", **fields)
    second = _metric_claim(text="合计 = SUM(amount)", **fields)
    second.sources[0].anchor["doc_id"] = "b"
    plan = NativePlan(_mapped_docs(), [first, second], True)
    plan.build()
    assert first.destination == second.destination == "pending_metrics"
    assert first.ref == second.ref and first.ref
    assert not plan.physical and not plan.bindings
    assert "整数" in plan.assets[first.ref].payload["scope"]
    assert first.unbound_evidence["definition"] == second.unbound_evidence["definition"]
    assert not list(validate_tree(plan.docs, "warehouse"))


def test_cross_document_mapping_cannot_discard_unresolved_filters():
    fields = dict(business_domain="demo", precision="整数", grain="eventid")
    first = _metric_claim(text="合计=SUM(amount)", **fields)
    second = _metric_claim(text="合计 = SUM(amount)", **fields)
    second.sources[0].anchor["doc_id"] = "b"
    texts = {
        ("b", "v1"): "## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n| category = 'A' | 必须执行 |"
    }
    docs = _mapped_docs()
    plan = NativePlan(docs, [first, second], True, zone_b_catalog=pinned(), document_texts=texts)
    assert plan.build() == [] and plan.review_blockers and plan.docs == docs
    assert first.destination == second.destination == "review_blocker"


def test_cross_document_pending_wrapper_without_physical_proof_blocks():
    docs = _mapped_docs()
    fields = dict(business_domain="demo")
    wrapper = _metric_claim(text="| 聚合方式 | `SUM(amount)` |", formula="SUM(amount)", **fields)
    assignment = _metric_claim(text="合计 = SUM(amount)", **fields)
    assignment.sources[0].anchor["doc_id"] = "b"
    plan = NativePlan(docs, [wrapper, assignment], True)
    assert plan.build() == [] and plan.docs == docs
    assert (
        plan.review_blockers and wrapper.destination == assignment.destination == "review_blocker"
    )


@pytest.mark.parametrize("mismatch", ["grain", "unit", "object"])
def test_cross_document_variants_require_identical_measurements(mismatch):
    claims = [claim(), claim(doc="b")]
    claims[1].statement = claims[1].statement.model_copy(update={mismatch: "other"})
    texts = {(doc, "v1"): SINGLE_TABLE for doc in "ab"}
    plan = NativePlan({}, claims, True, zone_b_catalog=pinned(), document_texts=texts)
    assert plan.build() == [] and plan.review_blockers
    assert {c.destination for c in claims} == {"review_blocker"}
    assert not plan.docs and not plan.physical


def test_dimension_requires_unique_field_and_concept_in_either_binding_order():
    assets = build_assets(_mapped_docs())
    binding = assets["binding:demo__category"]
    ref = binding.payload["concept_ref"]
    fields = ["category", "missing", "category"]
    for extra, accepted in (
        (dict(dataset="other.events"), True),
        (dict(payload=dict(binding.payload, concept_ref="absent")), False),
        (dict(payload=dict(binding.payload, fields=["events.daykey"])), False),
        (dict(payload=dict(binding.payload, fields=["events.category", "events.daykey"])), False),
    ):
        sibling = {"binding:demo__other": binding.model_copy(update=extra)}
        for tree in (assets | sibling, sibling | assets):
            result = supported_dimensions(tree, "demo", "events", fields)
            assert result == ([ref, ref] if accepted else [])
    for keys in (["events.category", "events.daykey"], ["events.category"] * 2):
        multi = binding.model_copy(update=dict(payload=dict(binding.payload, fields=keys)))
        assert not supported_dimensions(assets | {binding.ref: multi}, "demo", "events", fields)
    concept = assets.pop(ref)
    assert not supported_dimensions(assets, "demo", "events", fields)
    assets[ref] = concept.model_copy(update=dict(payload=dict(ontology="other")))
    assert not supported_dimensions(assets, "demo", "events", fields)


def test_mixed_physical_evidence_separates_omitted_empty_and_conflicting_items():
    legacy, empty, verified = [claim(target=target) for target in ("旧版", "无证据", "已核验")]
    key = semantic_fingerprint(verified.statement)
    empty.sources[0].rules = [
        dict(fingerprint=semantic_fingerprint(empty.statement), physical_evidence=[])
    ]
    item = dict(candidate_id="c1", formula=FORMULA, formula_span=FORMULA, source_tables=[TABLE])
    document = DOCUMENT + f"## 公式\n{FORMULA}\n来源表 hive.demo.other"
    freeze_claim(empty, document)
    for table in (TABLE, "hive.demo.other"):
        other = dict(item, candidate_id="c2", source_tables=[table])
        verified.sources[0].rules = [
            dict(fingerprint=key, physical_evidence=[raw]) for raw in (item, other)
        ]
        for group in ([legacy, empty, verified], [verified, empty, legacy]):
            freeze_claim(verified, document)
            candidates, _ = document_variants(group, document, {}, {})
            by_target = {c.claim.statement.target: c for c in candidates}
            assert len(candidates) == 3
            assert by_target["无证据"].evidence.source_tables == []
            assert by_target["旧版"].evidence.source_tables == []
            assert all(candidate.ambiguous for candidate in candidates)
            assert TABLE in by_target["已核验"].evidence.source_tables
        (standalone,), _ = document_variants([verified], document, {}, {})
        assert standalone.ambiguous == (table != TABLE)


@pytest.mark.parametrize(
    "formula, sql, expected",
    [
        (FORMULA, FORMULA, True),
        (FORMULA, FORMULA.lower(), False),
        ("SUM(amount)", "sum(amount)", True),
        ("SUM((", "SUM((", False),
        ("SUM(amount) -- comment", "SUM(amount) -- comment", False),
    ],
)
def test_metric_identity_requires_parsed_equivalence_even_for_identical_text(
    formula, sql, expected
):
    rule = claim(text=formula).statement
    payload = dict(unit=rule.unit, description=formula + "\nscope", expression=dict(sql=sql))
    asset = SimpleNamespace(dataset="demo.events", payload=payload)
    assert same_metric(rule, asset, "scope", {}) is expected


def test_dimension_needs_unique_existing_concept_and_mapping():
    docs = _mapped_docs()
    ref = "concept:demo__category"
    assert not list(validate_tree(docs, "warehouse"))
    args = dict(zone_b_catalog=pinned(), document_texts={("a", "v1"): DOCUMENT})
    plan = NativePlan(docs, [claim()], True, **args)
    plan.build()
    assert not list(validate_tree(plan.docs, "warehouse"))
    (metric,) = plan.docs["semantic_models/demo.semantic_model.yaml"]["datasets"][0]["metrics"]
    assert metric["nonportable_extensions"][0]["data"]["supported_dimensions"] == [ref]
    assert NativePlan(plan.docs, [claim()], True, **args).build() == []
    metric["description"] = "已调整"
    changed = claim()
    assert NativePlan(plan.docs, [changed], True, **args).build() == []
    assert changed.destination == "conflict"


@pytest.mark.parametrize("code", ["GRAIN_CONFLICT", "DATASET_AMBIGUOUS", "FIELD_CONFLICT"])
def test_conflicting_dataset_never_leaves_partial_changes(code):
    model = existing_model()
    ds = model["datasets"][0]
    if code == "GRAIN_CONFLICT":
        ds["nonportable_extensions"][0]["data"]["grain"] = ["daykey"]
    elif code == "DATASET_AMBIGUOUS":
        model["datasets"].append(dict(ds, name="second"))
    else:
        ds["fields"][-1]["expression"]["sql"] = "daykey"
    group = [claim(), claim("filter", FILTER), claim("boundary", DIMENSION)]
    plan = _pinned_document_plan(
        {"semantic_models/demo.semantic_model.yaml": model}, group, DOCUMENT
    )
    assert plan.build() == []
    assert {c.destination for c in group} == {"review_blocker"}
    assert plan.review_blockers[0]["code"] == code
    assert not plan.bindings and not plan.field_pairs


def test_ineligible_variant_fails_closed(warehouse, sources):
    formula = FORMULA.replace("amount", "category")
    context = setup_release(warehouse, formula=formula)
    with warehouse[2]() as db:
        run = merged_run(db, context, formula=formula)
        materialize(db, run, settings=warehouse[0].app.state.settings, user_id=run.user_id)
        assert run.phase == "blocked" and run.blocker_code == "PHYSICAL_INELIGIBLE"
        assert run.proposal_id is None
        assert db.scalar(select(DistillationProposal)) is None
        assert db.scalar(select(ZoneCFile)) is None


def test_stale_baseline_cannot_materialize(warehouse, sources):
    context = setup_release(warehouse)
    with warehouse[2]() as db:
        run = merged_run(db, context)
        db.get(DtbPullConfig, "proj_dw").baseline_pending = True
        db.flush()
        with pytest.raises(AppError) as error:
            materialize(db, run, settings=warehouse[0].app.state.settings, user_id=run.user_id)
        assert error.value.status_code == 409
        assert db.scalar(select(DistillationProposal)) is None


def test_sibling_restrictions_and_cross_doc_target_isolation():
    from semantica_agent.modules.distillation.semantic_extract import _qualifiers

    filter_claim = claim("filter", FILTER, line=7)
    assert _qualifiers(
        filter_claim.statement,
        [part.strip() for part in FILTER.strip("|").split("|")],
        [],
    )
    filter_with_exc = claim("filter", FILTER, line=7)
    filter_with_exc.statement = filter_with_exc.statement.model_copy(
        update={"exceptions": ["测试单除外"]}
    )
    plan = _pinned_document_plan({}, [claim(), filter_with_exc], DOCUMENT + FIELD_LABELS)
    assert plan.build() and not plan.review_blockers
    assert filter_with_exc.destination == "pending_metrics" and not plan.physical

    single = f"## 涉及表\n- {TABLE}\n## 粒度\n- EventID\n"
    where = single + "## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n" + FILTER + "\n"
    sales = claim(target="Sales", text="SUM(amount)")
    refunds = claim(target="Refunds", doc="b", text="SUM(amount)")
    refunds_filter = claim("filter", FILTER, target="Refunds", doc="a", line=8)
    cross_plan = NativePlan(
        {},
        [sales, refunds, refunds_filter],
        True,
        zone_b_catalog=pinned(),
        document_texts={("a", "v1"): where, ("b", "v1"): single},
    )
    assert cross_plan.build() and cross_plan.physical == {sales.ref}
    assert sales.destination == "metric" and refunds.destination == "review_blocker"
    assert not cross_plan.bindings
    assert refunds_filter.destination == "review_blocker"
    assert [b["code"] for b in cross_plan.review_blockers] == ["BUSINESS_RULE_UNSUPPORTED"]
    from semantica_agent.modules.distillation.sql_variant_plan import document_variants

    variants, _ = document_variants([sales, refunds_filter], where, {}, {}, all_targets={"refunds"})
    assert len(variants) == 1 and not variants[0].evidence.required_filters


def test_empty_grain_section_negated_example_and_missing_lines_provenance():
    single = f"## 涉及表\n- {TABLE}\n## 粒度\n"
    sales = claim(target="Sales", text="SUM(amount)")
    sales.statement = sales.statement.model_copy(update={"grain": "EventID"})
    empty_grain_plan = _pinned_document_plan({}, [sales], single)
    assert empty_grain_plan.build() == []
    assert [b["code"] for b in empty_grain_plan.review_blockers] == ["GRAIN_UNPROVEN"]

    negated_doc = (
        f"## 涉及表\n- {TABLE}\n## 粒度\n- EventID\n"
        "## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n"
        "| category = 'A' | 并非仅示例，必须执行 |\n"
    )
    negated_sales = claim(target="Sales", text="SUM(amount)")
    negated_filter = claim(
        "filter", "| category = 'A' | 并非仅示例，必须执行 |", target="Sales", line=8
    )
    plan = _pinned_document_plan({}, [negated_sales, negated_filter], negated_doc)
    plan.build()
    assert not plan.review_blockers
    (model,) = [doc for path, doc in plan.docs.items() if path.startswith("semantic_models/")]
    (metric,) = model["datasets"][0]["metrics"]
    assert metric["nonportable_extensions"][0]["data"]["required_filters"] == ["category = 'A'"]
    assert plan.bindings


def test_cross_batch_business_dependency_and_mixed_scenario_with_blocked_variant():
    single = f"## 涉及表\n- {TABLE}\n## 粒度\n- EventID\n"
    first = _pinned_document_plan({}, [claim(target="Sales", text="SUM(amount)")], single)
    first.build()
    sales_ref = next(iter(first.sql_variant_refs))
    net = claim(target="Net", text="Net=Sales-Refunds", doc="b")
    net.statement = net.statement.model_copy(update={"formula": "Net=Sales-Refunds"})
    second = NativePlan(first.docs, [net], True, zone_b_catalog=pinned())
    second.build()
    assert len(second.unassigned) == 1
    assert next(iter(second.unassigned.values()))["depends_on_metrics"] == [sales_ref]

    from semantica_agent.modules.distillation.evidence_identity import Narrative

    blocked_sales = claim(target="Sales", text="SUM(amount)")
    scenario_claim = Claim(
        Narrative(
            target="销售看板",
            business_domain="统计",
            applicable_scope="全部",
            statement_type="scenario",
            assertion="销售看板包含 Sales",
            metric_names=["Sales"],
        ),
        [SimpleNamespace(anchor=dict(doc_id="b", version_id="v1", start_line=1, end_line=1))],
    )
    mixed_plan = _pinned_document_plan(
        {}, [blocked_sales, scenario_claim], f"## 涉及表\n- {TABLE}\n## 粒度\n"
    )
    assert mixed_plan.build() == []
    assert [b["code"] for b in mixed_plan.review_blockers] == ["GRAIN_UNPROVEN"]
    assert blocked_sales.destination == "review_blocker"
    assert scenario_claim.destination == "review_blocker"


@pytest.mark.parametrize("declared", [False, True])
def test_empty_zone_b_grain_candidates_only_allow_pending_metric(warehouse, sources, declared):
    _, _, factory, _ = warehouse
    document = DOCUMENT if declared else DOCUMENT.split("## 物理粒度")[0]
    context = setup_release(warehouse, document=document + FIELD_LABELS, grain="")
    item = propose(warehouse, context)
    assert item["status"] == "pending_review"
    docs = {f["file_path"]: f["structured_doc"] for f in item["files"]}
    assert not list(validate_tree(docs, "warehouse"))
    assert not any(path.startswith("semantic_models/") for path in docs)
    assert "DayKey" not in next(d["markdown"] for p, d in docs.items() if p.endswith(".md"))
    assert "尚未取得完整的物理粒度证明" in json.dumps(docs, ensure_ascii=False)
    with factory() as db:
        project = db.get(Project, "proj_dw")
        assets = analyze(
            db,
            project,
            docs,
            context[0]["b_snapshot_ref"],
            current_tree=False,
            include_yaml=False,
        )
        (metric,) = [a for a in assets.values() if a.kind == "pending_metric"]
        assert not metric.sql_eligible


@pytest.mark.parametrize("grain_section", ["## 物理粒度\n", "## 物理粒度\n按订单汇总\n"])
def test_explicit_invalid_grain_section_still_blocks_when_b_candidates_empty(grain_section):
    catalog = PinnedZoneBCatalog.from_tables(
        [
            dict(
                table_fqn=TABLE,
                columns=["Amount", "Category", "EventID", "DayKey"],
                grain_candidates=[],
                partition_columns=["DayKey"],
            )
        ],
        b_snapshot_ref="snapshot",
    )
    doc = f"## 涉及表\n- `{TABLE}`\n{grain_section}"
    sales = claim(target="Sales", text="SUM(amount)")
    plan = NativePlan({}, [sales], True, zone_b_catalog=catalog, document_texts={("a", "v1"): doc})
    assert plan.build() == []
    assert [b["code"] for b in plan.review_blockers] == ["GRAIN_UNPROVEN"]


def test_existing_dataset_appends_proven_fields_and_preserves_or_enforces_grain():
    catalog = PinnedZoneBCatalog.from_tables(
        [
            dict(
                table_fqn=TABLE,
                columns=["Amount", "ExtraAmt", "Category", "EventID", "DayKey"],
                grain_candidates=["EventID"],
                partition_columns=["DayKey"],
            )
        ],
        b_snapshot_ref="snapshot",
    )
    model = existing_model()
    grain_doc = f"## 涉及表\n- `{TABLE}`\n## 物理粒度\n- EventID\n"
    second = claim(target="Extra", text="SUM(ExtraAmt)")
    plan = NativePlan(
        {"semantic_models/demo.semantic_model.yaml": model},
        [second],
        True,
        zone_b_catalog=catalog,
        document_texts={("a", "v1"): grain_doc},
    )
    changes = plan.build()
    assert len(changes) == 1
    assert not list(validate_tree(plan.docs, "warehouse"))
    updated_ds = plan.docs["semantic_models/demo.semantic_model.yaml"]["datasets"][0]
    assert updated_ds["nonportable_extensions"][0]["data"]["grain"] == ["eventid"]
    assert any(
        f["name"] == "extraamt" and f["expression"]["sql"] == "ExtraAmt"
        for f in updated_ds["fields"]
    )

    grain_less_model = existing_model()
    grain_less_model["datasets"][0].pop("nonportable_extensions")
    explicit_grain_doc = f"## 涉及表\n- `{TABLE}`\n## 物理粒度\n- EventID\n"
    mismatch_plan = NativePlan(
        {"semantic_models/demo.semantic_model.yaml": grain_less_model},
        [claim(target="Extra", text="SUM(Amount)")],
        True,
        zone_b_catalog=catalog,
        document_texts={("a", "v1"): explicit_grain_doc},
    )
    assert mismatch_plan.build() == []
    assert [b["code"] for b in mismatch_plan.review_blockers] == ["GRAIN_CONFLICT"]

    renamed_model = existing_model()
    renamed_model["datasets"][0]["fields"][1]["name"] = "rev"
    dup_phys_plan = NativePlan(
        {"semantic_models/demo.semantic_model.yaml": renamed_model},
        [claim(target="Extra", text="SUM(Amount)")],
        True,
        zone_b_catalog=catalog,
        document_texts={("a", "v1"): grain_doc},
    )
    assert dup_phys_plan.build() == []
    assert [b["code"] for b in dup_phys_plan.review_blockers] == ["FIELD_CONFLICT"]


def test_unbound_fallback_scope_reuse_coexistence_and_legacy_one_part_scope():
    missing_doc = "## 涉及表\n- `hive.demo.missing_events`\n"

    def make_claim(scope_name, *, doc="a", text="SUM(Amount)", start=None, end=None):
        c = claim(doc=doc, text=text)
        c.statement = c.statement.model_copy(
            update=dict(applicable_scope=scope_name, effective_from=start, effective_to=end)
        )
        return c

    first = make_claim("变体A")
    plan1 = _pinned_document_plan({}, [first], missing_doc)
    assert plan1.build()
    assert not list(validate_tree(plan1.docs, "warehouse"))
    (ont_path,) = [p for p in plan1.docs if p.startswith("ontology/")]
    (pm1,) = plan1.docs[ont_path]["annotations"]["semantica"]["pending_metrics"]
    assert pm1["scope"].split(" · ") == [
        "统计",
        "事件",
        "变体A",
        "不适用",
        "不适用",
        "起始不限",
        "截止不限",
    ]

    same_again = make_claim("变体A")
    plan_reuse = _pinned_document_plan(plan1.docs, [same_again], missing_doc)
    assert plan_reuse.build() == []
    assert same_again.destination == "reuse" and same_again.ref == pm1["ref"]

    other_scope = make_claim("变体B", doc="b", text="SUM(OtherAmount)")
    plan_coexist = _pinned_document_plan(plan1.docs, [other_scope], missing_doc, doc="b")
    assert plan_coexist.build()
    assert not list(validate_tree(plan_coexist.docs, "warehouse"))
    pms = plan_coexist.docs[ont_path]["annotations"]["semantica"]["pending_metrics"]
    assert len(pms) == 2 and pms[0]["ref"] != pms[1]["ref"]

    legacy_docs = json.loads(json.dumps(plan1.docs))
    legacy_docs[ont_path]["annotations"]["semantica"]["pending_metrics"][0]["scope"] = "变体A"
    legacy_other = make_claim("变体B", doc="b", text="SUM(OtherAmount)")
    legacy_plan = _pinned_document_plan(legacy_docs, [legacy_other], missing_doc, doc="b")
    assert legacy_plan.build()
    assert len(legacy_plan.docs[ont_path]["annotations"]["semantica"]["pending_metrics"]) == 2

    dated_docs = json.loads(json.dumps(plan1.docs))
    dated_docs[ont_path]["annotations"]["semantica"]["pending_metrics"][0]["scope"] = (
        "统计 · 事件 · 变体A · 不适用 · 不适用 · 2024-01-01 · 2024-12-31"
    )
    next_year = make_claim("变体A", start="2025-01-01", end="2025-12-31")
    date_plan = NativePlan(dated_docs, [next_year], True, zone_b_catalog=pinned())
    assert date_plan._metric_matches(next_year.statement) == []
    overlap = make_claim("变体A", start="2024-06-01", end="2025-06-01")
    assert len(date_plan._metric_matches(overlap.statement)) == 1
    diff_scope_overlap = make_claim("变体B", start="2024-06-01", end="2025-06-01")
    assert date_plan._metric_matches(diff_scope_overlap.statement) == []


def test_fullwidth_filter_header_preserves_mandatory_filter_and_unknown_header_blocks():
    for label in ("业务默认筛选(≥90%固定)", "业务默认筛选（≥９０％固定）"):
        fullwidth = (
            SINGLE_TABLE
            + "## WHERE 过滤条件\n| ｆｉｌｔｅｒ | type |\n|---|---|\n"
            + f"| Category = 'B' | {label} |\n"
        )
        ev, _ = extract_sql_variant_evidence(claim(), [], fullwidth)
        assert ev.required_filters == ["Category = 'B'"]
        plan = _pinned_document_plan({}, [_metric_claim()], fullwidth)
        assert plan.build() and not plan.review_blockers
        (model,) = [d for p, d in plan.docs.items() if p.startswith("semantic_models/")]
        metric = model["datasets"][0]["metrics"][0]
        assert metric["nonportable_extensions"][0]["data"]["required_filters"] == ["category = 'B'"]

    trailing_sep = (
        SINGLE_TABLE
        + "## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n"
        + "| Amount > 50 | 必须执行 |\n|---|---|\n"
    )
    ev_sep, _ = extract_sql_variant_evidence(claim(), [], trailing_sep)
    assert ev_sep.required_filters == ["Amount > 50"]

    unknown_sep = SINGLE_TABLE + "## WHERE 过滤条件\n| Amount IS UNKNOWN | 必须执行 |\n|---|---|\n"
    ev_unk, _ = extract_sql_variant_evidence(claim(), [], unknown_sep)
    assert ev_unk.required_filters == ["Amount IS UNKNOWN"]

    for pred in ("Amount ISNULL", "Amount NOTNULL"):
        sep_doc = SINGLE_TABLE + f"## WHERE 过滤条件\n| {pred} | 必须执行 |\n|---|---|\n"
        ev_pred, _ = extract_sql_variant_evidence(claim(), [], sep_doc)
        assert ev_pred.required_filters == [pred]

    not_sep = SINGLE_TABLE + "## WHERE 过滤条件\n| NOT Amount | 必须执行 |\n|---|---|\n"
    not_plan = _pinned_document_plan({}, [_metric_claim()], not_sep)
    assert not_plan.build() == [] and not_plan.review_blockers and not not_plan.docs

    fenced_where = SINGLE_TABLE + "## WHERE 过滤条件\n```md\n| Category = 'B' | 必须执行 |\n```\n"
    ev_fenced, _ = extract_sql_variant_evidence(claim(), [], fenced_where)
    assert ev_fenced.required_filters == ["Category = 'B'"]

    mixed_indent = SINGLE_TABLE + "## WHERE 过滤条件\n \t## 说明\n| Category = 'B' | 必须执行 |\n"
    ev_mixed, _ = extract_sql_variant_evidence(claim(), [], mixed_indent)
    assert ev_mixed.required_filters == ["Category = 'B'"]

    nested_fence = (
        SINGLE_TABLE
        + "## WHERE 过滤条件\n```\n> ```\n## 说明\n| Category = 'B' | 必须执行 |\n```\n"
    )
    ev_nested, _ = extract_sql_variant_evidence(claim(), [], nested_fence)
    assert ev_nested.required_filters == ["Category = 'B'"]

    from semantica_agent.modules.distillation.sql_variant_plan import unsafe_public_text

    for leaked in (
        "zx * `单价`",
        "`订单`.`金额`",
        "zx ISNULL",
        "zx & 2",
        "按 NOT Amount 筛选",
        "按 NOT Amount，筛选",
        "按 zx AND zy, 过滤",
        "| zx AND zy |",
        "按 `zx AND zy` 过滤",
        "按 `zx` AND `zy` 过滤",
        "按 `Amount` AND `Category` 过滤",
        "按 `Amount` AND `Category`（必选）",
        "按 `Amount` AND `类别` 过滤",
        "按 `` `zx` AND `zy` `` 过滤",
        "zx AND zy",
        "zx COLLATE utf8_bin",
    ):
        assert unsafe_public_text(leaked)
    for safe_prose in ("仅统计已出票订单", "实付金额 - 退款金额", "A/B", "non-refundable"):
        assert not unsafe_public_text(safe_prose)
    prose_default_plan = _pinned_document_plan(
        {}, [_metric_claim()], SINGLE_TABLE + "## WHERE 过滤条件\n- 默认范围 >=90%\n"
    )
    assert prose_default_plan.build() and not prose_default_plan.review_blockers

    for bad_note_doc in (
        SINGLE_TABLE
        + "## WHERE 过滤条件\n| 说明 | 备注 |\n|---|---|\n| Amount AND Category | 必须执行 |\n",
        SINGLE_TABLE
        + "## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n| | 必须仅统计已付款订单 |\n",
        SINGLE_TABLE + "## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n| — | 必需执行 |\n",
        SINGLE_TABLE + "## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n| | 不得计入退款 |\n",
        SINGLE_TABLE + "## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n| | 仅限已付款订单 |\n",
        SINGLE_TABLE + "## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n| | 不统计退款 |\n",
        SINGLE_TABLE + "## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n| | 只计入已付款订单 |\n",
        SINGLE_TABLE + "## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n| | 不纳入退款订单 |\n",
        SINGLE_TABLE + "## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n| | 仅包括已付款订单 |\n",
        SINGLE_TABLE + "## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n| | 不允许计入退款 |\n",
        SINGLE_TABLE + "## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n| | 过滤掉退款订单 |\n",
        SINGLE_TABLE + "## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n| | 仅保留已付款订单 |\n",
        SINGLE_TABLE + "## WHERE 过滤条件\n- 必须仅统计已付款订单\n",
        SINGLE_TABLE + "## WHERE 过滤条件\n- 不统计退款\n",
        SINGLE_TABLE + "## WHERE 过滤条件\n- 只计入已付款订单\n",
        SINGLE_TABLE + "## WHERE 过滤条件\n- 不纳入退款订单\n",
        SINGLE_TABLE + "## WHERE 过滤条件\n- 仅包括已付款订单\n",
        SINGLE_TABLE + "## WHERE 过滤条件\n- 不允许计入退款\n",
        SINGLE_TABLE + "## WHERE 过滤条件\n- 过滤掉退款订单\n",
        SINGLE_TABLE + "## WHERE 过滤条件\n- 仅保留已付款订单\n",
        SINGLE_TABLE + "## WHERE 过滤条件\n| 说明 | 备注 |\n|---|---|\n| 限制条件 | 默认筛选 |\n",
    ):
        note_only_plan = _pinned_document_plan({}, [_metric_claim()], bad_note_doc)
        if "Amount AND Category" in bad_note_doc:
            assert note_only_plan.build() == [] and note_only_plan.review_blockers
        else:
            assert note_only_plan.build() and note_only_plan.unbound_variant_refs
            assert not note_only_plan.physical

    for bad_doc in (
        fullwidth.replace("ｆｉｌｔｅｒ", "未知表头"),
        SINGLE_TABLE
        + "## WHERE 过滤条件\n| 条件 | filter | 说明 |\n|---|---|---|\n"
        + "| — | Amount > 50 | 必须执行 |\n",
        SINGLE_TABLE
        + "## WHERE 过滤条件\n| 条件 | filter | 说明 |\n|---|---|---|\n"
        + "| Category = 'B' | Amount > 50 | 必须执行 |\n",
        SINGLE_TABLE + "## WHERE 过滤条件\n| — | 必须执行 | Amount > 50 |\n",
        SINGLE_TABLE + "## WHERE 过滤条件\n| 条件 | 必须执行 | Amount > 50 |\n",
        SINGLE_TABLE + "## WHERE 过滤条件\n| Category = 'B' | 必须执行 | Amount > 50 |\n",
        SINGLE_TABLE + "## WHERE 过滤条件\nAmount > 50\n",
        SINGLE_TABLE + "## WHERE 过滤条件\n-\tAmount > 50\n--\n",
        SINGLE_TABLE + "## WHERE 过滤条件\n> Amount > 50\n--\n",
        SINGLE_TABLE + "## WHERE 过滤条件\n    Amount > 50\n---\n",
    ):
        blocked = _pinned_document_plan({}, [_metric_claim()], bad_doc)
        if "未知表头" in bad_doc:
            assert blocked.build() == [] and blocked.review_blockers
            assert blocked.review_blockers[0]["code"] == "FILTER_REJECTED"
        else:
            assert blocked.build() and blocked.unbound_variant_refs
        assert not blocked.physical


@pytest.mark.parametrize(
    "section",
    [
        "## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n| category = 'A' | 必须执行 |",
        (
            "### WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n"
            "| Category = 'B' | 业务默认筛选(≥90%固定) |"
        ),
        "## ＷＨＥＲＥ 过滤条件\n| 条件 | 说明 |\n|---|---|\n| category = 'A' | 必须执行 |",
        "## WHERE 过滤条件 ##\n| 条件 | 说明 |\n|---|---|\n| category = 'A' | 必须执行 |",
        "WHERE 过滤条件\n--\n| 条件 | 说明 |\n|---|---|\n| category = 'A' | 必须执行 |",
        "WHERE 过滤条件\n=\n| 条件 | 说明 |\n|---|---|\n| category = 'A' | 必须执行 |",
        "WHERE\n过滤条件\n---\n| Category = 'A' | 必须执行 |",
        "WHERE\\\n过滤条件\n---\n| Category = 'A' | 必须执行 |",
        "## **WHERE 过滤条件**\n| Category = 'A' | 必须执行 |",
        "> ## WHERE 过滤条件\n> | Category = 'A' | 必须执行 |",
        "- ## WHERE 过滤条件\n  | 条件 | 说明 |\n  |---|---|\n  | Category = 'A' | 必须执行 |",
        "1. WHERE 过滤条件\n   ---\n   | Category = 'A' | 必须执行 |",
        "10. 迁移\n\n    ## WHERE 过滤条件\n    | Category = 'B' | 必须执行 |",
        "> 10. 迁移\n>\n>     ## WHERE 过滤条件\n>     | Category = 'B' | 必须执行 |",
        "10. ```md\n    例子\n    ```\n\n    ## WHERE 过滤条件\n    | Category = 'B' | 必须执行 |",
        "- > ## WHERE 过滤条件\n  > | Category = 'B' | 必须执行 |",
        "- - ## WHERE 过滤条件\n    | Category = 'B' | 必须执行 |",
        "- 迁移\n\n\t## WHERE 过滤条件\n\t| Category = 'B' | 必须执行 |",
        "1. 迁移\n\n\t## WHERE 过滤条件\n\t| Category = 'B' | 必须执行 |",
        "- 迁移\n\n  \t## WHERE 过滤条件\n  \t| Category = 'B' | 必须执行 |",
        "1. 迁移\n\n   \t## WHERE 过滤条件\n   \t| Category = 'B' | 必须执行 |",
        "-     code\n\n    ## WHERE 过滤条件\n    | Category = 'B' | 必须执行 |",
        "### 物理粒度\n- category",
    ],
)
def test_identical_fingerprint_cross_doc_and_single_doc_respects_physical_context(section):
    from semantica_agent.modules.distillation.synthesis_draft import _separate_variants

    fields = dict(business_domain="demo", precision="整数", grain="eventid")
    first = _metric_claim(text="合计=SUM(amount)", **fields)
    second = _metric_claim(text="合计=SUM(amount)", **fields)
    second.sources[0].anchor["doc_id"] = "b"
    key = semantic_fingerprint(first.statement)
    merged = Claim(first.statement, [first.sources[0], second.sources[0]])
    texts = {
        ("a", "v1"): "合计=SUM(amount)",
        ("b", "v1"): f"合计=SUM(amount)\n\n{section}",
    }
    docs = _mapped_docs()
    separated = _separate_variants({key: merged}, texts)
    assert len(separated) == 2
    plan_sep = NativePlan(
        docs, list(separated.values()), True, zone_b_catalog=pinned(), document_texts=texts
    )
    assert plan_sep.build() == [] and plan_sep.review_blockers and plan_sep.docs == docs

    plan_merged = NativePlan(docs, [merged], True, zone_b_catalog=pinned(), document_texts=texts)
    assert plan_merged.build() == [] and plan_merged.review_blockers and plan_merged.docs == docs

    single_b = _metric_claim(text="合计=SUM(amount)", **fields)
    single_b.sources[0].anchor["doc_id"] = "b"
    plan_b = NativePlan(docs, [single_b], True, zone_b_catalog=pinned(), document_texts=texts)
    assert plan_b.build() == [] and plan_b.review_blockers and plan_b.docs == docs

    admitted_plan = _pinned_document_plan(docs, [first], texts[("a", "v1")])
    assert admitted_plan.build()
    reuse_b = _metric_claim(text="合计=SUM(amount)", **fields)
    reuse_b.sources[0].anchor["doc_id"] = "b"
    plan_reuse = NativePlan(
        admitted_plan.docs, [reuse_b], True, zone_b_catalog=pinned(), document_texts=texts
    )
    assert plan_reuse.build() == [] and plan_reuse.review_blockers


@pytest.mark.parametrize("bound", [False, True])
def test_reused_variant_reconciles_superseded_doc_and_retains_valid_peer(warehouse, sources, bound):
    from dataclasses import asdict

    from native_adp_helpers import JOBS
    from test_build_incremental import execute

    from semantica_agent.modules.builds.events import drain
    from semantica_agent.modules.distillation import approved_evidence
    from semantica_agent.modules.distillation.synthesis_draft import (
        _claims,
        _document_texts,
        _merge_reused_evidence,
        _separate_variants,
    )
    from semantica_agent.modules.distillation.topic_evidence import freeze_topics
    from semantica_agent.modules.distillation.usecases import _load_baseline_file_records
    from semantica_agent.modules.iam.usecases import resolve_job_actor
    from semantica_agent.modules.semantics.batch_validator import validate_zone_c_batch_overlay
    from semantica_agent.modules.semantics.promotions import pending_history

    client, _, factory, _ = warehouse
    shorthand = "- 聚合: `SUM(...)`"
    table = TABLE if bound else "hive.demo.absent"
    base_doc = f"## 涉及表\n- {table}\n## 粒度\n- EventID\n"
    frozen, user, v1 = setup_release(warehouse, base_doc)
    with factory.begin() as db:
        run1 = _new_run(db, user, "init", frozen)
        run1.phase = "merged"
        add_document(db, run1, v1, formula_only=True, extra=[("definition", shorthand, "rule")])
        materialize(db, run1, settings=client.app.state.settings, user_id=user)
        pid1 = run1.proposal_id
        assert pid1, run1.blocker
    commit(client, data(client.get(f"{REVIEW}/items/{pid1}")))
    frozen = freeze_sources(**publish(client, "proj_dw"))

    task_b = stage(client, f"\n统计范围。\n{FORMULA}\n{base_doc}\n## 补充\n", "proj_dw", "other.md")
    v_b = confirm(client, client.app.state.settings, task_b)["version_id"]
    frozen_b = freeze_sources(**publish(client, "proj_dw"))
    with factory.begin() as db:
        run_b = _new_run(db, user, "add_b", frozen_b)
        run_b.phase = "merged"
        add_document(db, run_b, v_b, formula_only=True, extra=[("definition", shorthand, "rule")])
        materialize(db, run_b, settings=client.app.state.settings, user_id=user)
        pid_b = run_b.proposal_id
        assert pid_b, run_b.blocker
    approved_b = data(decide(client, data(client.get(f"{REVIEW}/items/{pid_b}"))))
    assert approved_b["status"] == "approved" and approved_b["commit_status"] == "evidence_only"
    drain(client.app.state.engine, client.app.state.settings)
    execute(client, data(client.get(JOBS))["active_job_id"])

    task_v2 = stage(
        client,
        f"\n统计范围。\n{FORMULA}\n{shorthand}\n{base_doc}\n## 补充\n",
        "proj_dw",
        "orders.md",
    )
    v2 = confirm(client, client.app.state.settings, task_v2)["version_id"]
    with factory.begin() as db:
        run2 = _new_run(db, user, "v2", frozen)
        run2.phase = "merged"
        add_document(db, run2, v2, extra=[("definition", shorthand, "rule")])
        claims = _claims(db, [run2])
        baseline = _load_baseline_file_records(db, "proj_dw")
        docs = {path: row.structured_doc for path, row in baseline.items()}
        catalog = PinnedZoneBCatalog.from_session(db, "proj_dw", frozen["b_snapshot_ref"])
        texts, lines = _document_texts(db, "proj_dw", claims)
        claims = _separate_variants(claims, texts)
        plan = NativePlan(
            docs,
            list(claims.values()),
            True,
            zone_b_catalog=catalog,
            document_texts=texts,
            document_lines=lines,
        )
        changes = plan.build()
        anchors = _merge_reused_evidence(db, "proj_dw", baseline, plan, changes)
        assert {a["version_id"] for a in anchors} == {v2, v_b}
        assert all(a["target_ref"] for a in anchors)
        if not bound:
            assert not plan.bindings
        result = validate_zone_c_batch_overlay(
            pending_history=lambda refs: pending_history(db, "proj_dw", refs),
            baseline_files=baseline,
            project_type="warehouse",
            changes=changes,
        )
        assert result.valid, result.issues
        files = [asdict(f) for f in result.prepared_files]
        impact = result.impact_summary
        freeze_topics(db, "proj_dw", files, impact, plan.bindings, 1)
        project = db.get(Project, "proj_dw")
        actor = resolve_job_actor(db, user_id=user, job_id=run2.run_id)
        duplicate = approved_evidence.freeze(
            db, project, actor, files, impact, anchors, [], [], plan.bindings
        )
        assert duplicate is None and impact["evidence_only"]
        assert any(v1 in change["removed"][0] for change in impact["evidence_changes"])


@pytest.mark.parametrize("bound", [False, True])
def test_reused_bound_and_pending_preview_adoption_and_approval(warehouse, sources, bound):
    client, _, factory, _ = warehouse
    shorthand = "- 聚合: `SUM(...)`"
    table = TABLE if bound else "hive.demo.absent"
    base_doc = f"## 涉及表\n- {table}\n## 粒度\n- EventID\n"
    frozen, user, v1 = setup_release(warehouse, base_doc)
    with factory.begin() as db:
        run1 = _new_run(db, user, "init", frozen)
        run1.phase = "merged"
        add_document(db, run1, v1, formula_only=True, extra=[("definition", shorthand, "rule")])
        materialize(db, run1, settings=client.app.state.settings, user_id=user)
        pid1 = run1.proposal_id
        assert pid1, run1.blocker
    commit(client, data(client.get(f"{REVIEW}/items/{pid1}")))
    frozen = freeze_sources(**publish(client, "proj_dw"))

    task_b1 = stage(
        client,
        f"\n统计范围。\n{FORMULA}\n{shorthand}\n{base_doc}\n## 补充\n",
        "proj_dw",
        "other.md",
    )
    v_b1 = confirm(client, client.app.state.settings, task_b1)["version_id"]
    frozen2 = freeze_sources(**publish(client, "proj_dw"))
    with factory.begin() as db:
        run2 = _new_run(db, user, "v_b1", frozen2)
        run2.phase = "merged"
        add_document(db, run2, v_b1, extra=[("definition", shorthand, "rule")])
        materialize(db, run2, settings=client.app.state.settings, user_id=user)
        pid2 = run2.proposal_id
        run2_id = run2.run_id
        assert pid2, run2.blocker
        proposal2 = db.get(DistillationProposal, pid2)
        check_routes(db, proposal2, [run2])
        from semantica_agent.modules.distillation.usecases import _revision_digest

        rev2 = db.scalar(select(DistillationRevision).filter_by(proposal_id=pid2, revision=1))
        full_items = json.loads(rev2.evidence_items_json)
        orig_sha = rev2.evidence_sha256
        shorthand_row = next(
            r
            for r in db.scalars(select(Evidence).filter_by(run_id=run2_id))
            if r.rules[0]["rule"]["assertion"] == shorthand
        )
        reduced_items = [
            ev
            for ev in full_items
            if not (
                ev.get("version_id") == v_b1
                and ev.get("start_line") == shorthand_row.anchor["start_line"]
            )
        ]
        rev2.evidence_items_json = json.dumps(reduced_items)
        rev2.evidence_sha256 = _revision_digest(rev2, json.loads(rev2.impact_summary_json))
        db.flush()
        with pytest.raises(AppError) as missing_shorthand:
            check_routes(db, proposal2, [run2])
        assert missing_shorthand.value.code == "SYNTHESIS_UNRESOLVED"
        rev2.evidence_items_json = json.dumps(full_items)
        rev2.evidence_sha256 = orig_sha
        db.flush()
    item2 = data(client.get(f"{REVIEW}/items/{pid2}"))
    assert item2["impact_summary"]["evidence_only"]
    assert {s["version_id"] for s in item2["evidence_items"]} == {v1, v_b1}
    assert all(s["target_ref"] for s in item2["evidence_items"])

    task_b2 = stage(
        client,
        f"\n统计范围。\n\n{FORMULA}\n{shorthand}\n{base_doc}\n## 补充\n",
        "proj_dw",
        "other.md",
    )
    v_b2 = confirm(client, client.app.state.settings, task_b2)["version_id"]
    frozen3 = freeze_sources(**publish(client, "proj_dw"))
    with factory.begin() as db:
        run3 = _new_run(db, user, "v_b2", frozen3)
        run3.proposal_id = pid2
        run3.revision = 1
        run3.previous_id = run2_id
        run3.phase = "merged"
        add_document(
            db,
            run3,
            v_b2,
            extra=[("definition", shorthand, "rule"), ("skip", "## 补充", "skip")],
        )
        preview_row = materialize(db, run3, settings=client.app.state.settings, user_id=user)
        assert preview_row is not None, run3.blocker
        assert all(item["target_ref"] for item in preview_row.draft["evidence_items"])
        assert {item["version_id"] for item in preview_row.draft["evidence_items"]} == {v1, v_b2}
    preview = data(client.get(f"{REVIEW}/items/{pid2}/re-reason"))
    assert preview and preview["preview_id"].startswith("synth_")
    revised = data(
        client.patch(
            f"{REVIEW}/items/{pid2}/draft",
            json=dict(expected_revision=1, preview_id=preview["preview_id"]),
        )
    )
    assert revised["current_revision"] == 2
    assert revised["impact_summary"]["evidence_only"]
    assert {s["version_id"] for s in revised["evidence_items"]} == {v1, v_b2}
    approved = data(decide(client, revised))
    assert approved["status"] == "approved" and approved["commit_status"] == "evidence_only"


def test_unchanged_multi_owner_reused_variants_are_clean_noop(warehouse, sources):
    client, _, factory, _ = warehouse
    base_doc = f"## 涉及表\n- {TABLE}\n## 粒度\n- EventID\n"
    f1 = "SUM(Amount)"
    f2 = "AVG(Amount)"
    frozen, user, v1 = setup_release(warehouse, base_doc, f1)
    with factory.begin() as db:
        r1 = _new_run(db, user, "m1", frozen, target="指标甲")
        r1.phase = "merged"
        add_document(db, r1, v1, formula=f1, formula_only=True)
        materialize(db, r1, settings=client.app.state.settings, user_id=user)
        p1 = r1.proposal_id
    commit(client, data(client.get(f"{REVIEW}/items/{p1}")))
    frozen = freeze_sources(**publish(client, "proj_dw"))

    task2 = stage(client, f"\n统计范围。\n{f2}\n{base_doc}\n## 补充\n", "proj_dw", "second.md")
    v2 = confirm(client, client.app.state.settings, task2)["version_id"]
    frozen = freeze_sources(**publish(client, "proj_dw"))
    with factory.begin() as db:
        r2 = _new_run(db, user, "m2", frozen, target="指标乙")
        r2.phase = "merged"
        add_document(db, r2, v2, formula=f2, formula_only=True)
        materialize(db, r2, settings=client.app.state.settings, user_id=user)
        p2 = r2.proposal_id
    commit(client, data(client.get(f"{REVIEW}/items/{p2}")))
    frozen = freeze_sources(**publish(client, "proj_dw"))

    with factory.begin() as db:
        re1 = _new_run(db, user, "noop", frozen, target="指标甲")
        re2 = _new_run(db, user, "noop", frozen, target="指标乙")
        re1.phase = re2.phase = "merged"
        add_document(db, re1, v1, formula=f1, formula_only=True)
        add_document(db, re2, v2, formula=f2, formula_only=True)
        assert materialize(db, re1, settings=client.app.state.settings, user_id=user) is None
        assert not re1.proposal_id and not re2.proposal_id and not re1.blocker and not re2.blocker


def test_superseded_doc_switching_variant_drops_stale_anchor_and_mixed_excluded_preview_empty(
    warehouse, sources
):
    from native_adp_helpers import JOBS
    from test_build_incremental import execute

    from semantica_agent.modules.builds.events import drain
    from semantica_agent.modules.distillation.synthesis_draft import (
        _claims,
        _document_texts,
        _merge_reused_evidence,
        _separate_variants,
    )
    from semantica_agent.modules.distillation.synthesis_preview import merged_anchors
    from semantica_agent.modules.distillation.usecases import _load_baseline_file_records

    client, _, factory, _ = warehouse
    doc_a = (
        f"## 涉及表\n- {TABLE}\n## 粒度\n- EventID\n"
        "## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n| Category = 'A' | 必须执行 |\n"
    )
    doc_b_v2 = doc_a.replace("'A'", "'B'")
    frozen, user, v_a = setup_release(warehouse, doc_a)
    with factory.begin() as db:
        r1 = _new_run(db, user, "init_a", frozen)
        r1.phase = "merged"
        add_document(db, r1, v_a, formula_only=True)
        materialize(db, r1, settings=client.app.state.settings, user_id=user)
        p1 = r1.proposal_id
    commit(client, data(client.get(f"{REVIEW}/items/{p1}")))
    frozen = freeze_sources(**publish(client, "proj_dw"))

    task_b1 = stage(client, f"\n统计范围。\n{FORMULA}\n{doc_a}\n## 补充\n", "proj_dw", "other.md")
    v_b1 = confirm(client, client.app.state.settings, task_b1)["version_id"]
    frozen_b1 = freeze_sources(**publish(client, "proj_dw"))
    with factory.begin() as db:
        r_b1 = _new_run(db, user, "add_b1", frozen_b1)
        r_b1.phase = "merged"
        add_document(db, r_b1, v_b1, formula_only=True)
        materialize(db, r_b1, settings=client.app.state.settings, user_id=user)
        p_b1 = r_b1.proposal_id
    approved_b1 = data(decide(client, data(client.get(f"{REVIEW}/items/{p_b1}"))))
    assert approved_b1["commit_status"] == "evidence_only"
    drain(client.app.state.engine, client.app.state.settings)
    execute(client, data(client.get(JOBS))["active_job_id"])

    task_b2 = stage(
        client, f"\n统计范围。\n{FORMULA}\n{doc_b_v2}\n## 补充\n", "proj_dw", "other.md"
    )
    v_b2 = confirm(client, client.app.state.settings, task_b2)["version_id"]
    with factory.begin() as db:
        run_mix = _new_run(db, user, "switch", frozen)
        run_mix.phase = "merged"
        add_document(db, run_mix, v_a, formula_only=True)
        add_document(db, run_mix, v_b2, formula_only=True)
        claims = _claims(db, [run_mix])
        baseline = _load_baseline_file_records(db, "proj_dw")
        docs = {path: row.structured_doc for path, row in baseline.items()}
        catalog = PinnedZoneBCatalog.from_session(db, "proj_dw", frozen["b_snapshot_ref"])
        texts, lines = _document_texts(db, "proj_dw", claims)
        claims = _separate_variants(claims, texts)
        plan = NativePlan(
            docs,
            list(claims.values()),
            True,
            zone_b_catalog=catalog,
            document_texts=texts,
            document_lines=lines,
        )
        changes = plan.build()
        reused = _merge_reused_evidence(db, "proj_dw", baseline, plan, changes)
        assert {a["version_id"] for a in reused} == {v_a}

        run_excl_doc = _new_run(db, user, "excl_doc", frozen)
        run_excl_doc.phase = "merged"
        add_document(db, run_excl_doc, v_a, formula_only=True)
        claims_e = _claims(db, [run_excl_doc])
        texts_e, lines_e = _document_texts(db, "proj_dw", claims_e)
        plan_e = NativePlan(
            docs,
            list(claims_e.values()),
            True,
            zone_b_catalog=catalog,
            document_texts=texts_e,
            document_lines=lines_e,
        )
        changes_e = plan_e.build()
        reused_e = _merge_reused_evidence(
            db, "proj_dw", baseline, plan_e, changes_e, run_ids=[run_excl_doc.run_id]
        )
        assert {a["version_id"] for a in reused_e} == {v_a}

        from semantica_agent.modules.distillation.synthesis_preview import _evidence
        from semantica_agent.modules.documents.models import ZoneADocument

        doc_b_row = db.get(ZoneADocumentVersion, v_b2)
        doc_b_parent = db.get(ZoneADocument, doc_b_row.doc_id)
        doc_b_parent.is_deprecated = True
        db.flush()
        reused_withdrawn = _merge_reused_evidence(
            db, "proj_dw", baseline, plan_e, changes_e, run_ids=[run_excl_doc.run_id]
        )
        assert {a["version_id"] for a in reused_withdrawn} == {v_a}
        doc_b_parent.is_deprecated = False
        db.flush()

        rev_prior = db.scalar(select(DistillationRevision).filter_by(proposal_id=p1, revision=1))
        saved_items = rev_prior.evidence_items_json
        doc_a_row = db.get(ZoneADocumentVersion, v_a)
        rev_prior.evidence_items_json = json.dumps(
            [
                dict(
                    evidence_id="ev_prior_empty",
                    source_type="zone_a",
                    target_ref="",
                    doc_id=doc_a_row.doc_id,
                    version_id=v_a,
                    start_line=1,
                    end_line=1,
                )
            ]
        )
        for src in ("b_zone_alignment", "correction"):
            r_excl = _new_run(db, user, src, frozen, source=src)
            r_excl.phase = "merged"
            add_document(
                db,
                r_excl,
                v_a,
                formula_only=False,
                extra=[("skip", "## 补充", "skip")],
            )
            rows = list(db.scalars(select(Evidence).filter_by(run_id=r_excl.run_id)))
            rows[0].rules = [dict(rows[0].rules[0], destination="reference", target_ref="")]
            rows[1].rules = [dict(rows[1].rules[0], destination="skip", target_ref="")]
            db.flush()
            assert merged_anchors(db, r_excl) == {}
            assert _evidence(db, r_excl, rev_prior)[1] == []
        r_pure_skip = _new_run(db, user, "pure_skip", frozen, source="b_zone_alignment")
        r_pure_skip.phase = "merged"
        add_document(db, r_pure_skip, v_a, formula_only=False, extra=[("skip", "## 补充", "skip")])
        ps_rows = list(db.scalars(select(Evidence).filter_by(run_id=r_pure_skip.run_id)))
        ps_rows[0].status = "EXCLUDED"
        ps_rows[0].required = False
        ps_rows[1].rules = [dict(ps_rows[1].rules[0], destination="skip", target_ref="")]
        db.flush()
        ps_items = _evidence(db, r_pure_skip, rev_prior)[1]
        assert len(ps_items) == 1 and ps_items[0].start_line == ps_rows[1].anchor["start_line"]
        extra_excl = [
            dict(
                evidence_id="ev_hist_other_id",
                source_type="zone_a",
                target_ref="",
                doc_id=doc_a_row.doc_id,
                version_id=v_a,
                start_line=ps_rows[0].anchor["start_line"],
                end_line=ps_rows[0].anchor["end_line"],
            )
        ]
        ps_items_extra = _evidence(db, r_pure_skip, rev_prior, extra_anchors=extra_excl)[1]
        assert len(ps_items_extra) == 1
        assert ps_items_extra[0].start_line == ps_rows[1].anchor["start_line"]
        saved_refs = rev_prior.evidence_refs_json
        rev_prior.evidence_refs_json = json.dumps(
            [f"{doc_a_row.doc_id}@{v_a}#L1-L1", "manual:review@v2"]
        )
        ps_refs, ps_items2 = _evidence(db, r_pure_skip, rev_prior)
        assert ps_refs == ["manual:review@v2"] and len(ps_items2) == 1
        rev_prior.evidence_items_json = json.dumps(
            [
                dict(
                    evidence_id="ev_manual_1",
                    source_type="manual",
                    target_ref="metric:demo__a",
                    excerpt="人工复核说明一",
                ),
                dict(
                    evidence_id="ev_manual_2",
                    source_type="manual",
                    target_ref="metric:demo__a",
                    excerpt="人工复核说明二",
                ),
            ]
        )
        _, manual_items = _evidence(db, r_pure_skip, rev_prior)
        assert {i.evidence_id for i in manual_items if i.source_type == "manual"} == {
            "ev_manual_1",
            "ev_manual_2",
        }
        rev_prior.evidence_refs_json = saved_refs
        rev_prior.evidence_items_json = saved_items
        db.flush()

        run_excl_hist = _new_run(db, user, "excl_hist", frozen_b1)
        run_excl_hist.phase = "merged"
        add_document(db, run_excl_hist, v_b1, formula_only=True)
        add_document(db, run_excl_hist, v_a, formula_only=True)
        eh_rows = list(db.scalars(select(Evidence).filter_by(run_id=run_excl_hist.run_id)))
        for row in eh_rows:
            if row.anchor["version_id"] == v_a:
                row.status = "EXCLUDED"
                row.required = False
        db.flush()
        eh_claims = _claims(db, [run_excl_hist])
        eh_texts, eh_lines = _document_texts(db, "proj_dw", eh_claims)
        eh_claims = _separate_variants(eh_claims, eh_texts)
        eh_plan = NativePlan(
            docs,
            list(eh_claims.values()),
            True,
            zone_b_catalog=catalog,
            document_texts=eh_texts,
            document_lines=eh_lines,
        )
        eh_changes = eh_plan.build()
        eh_reused = _merge_reused_evidence(
            db, "proj_dw", baseline, eh_plan, eh_changes, run_ids=[run_excl_hist.run_id]
        )
        assert {a["version_id"] for a in eh_reused} == {v_b1}


def test_worker_scoped_preload_ignores_unrelated_broken_doc_and_freezes_reused_evidence(
    warehouse, sources
):
    from semantica_agent.modules.distillation.synthesis_locks import lock_run
    from semantica_agent.modules.documents.models import ZoneADocumentVersion

    client, _, factory, _ = warehouse
    doc_a = (
        f"## 涉及表\n- {TABLE}\n## 粒度\n- EventID\n"
        "## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n| Category = 'A' | 必须执行 |\n"
    )
    doc_other = (
        f"## 涉及表\n- {TABLE}\n## 粒度\n- EventID\n"
        "## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n| Category = 'Z' | 必须执行 |\n"
    )
    frozen, user, v_a = setup_release(warehouse, doc_a)
    with factory.begin() as db:
        r1 = _new_run(db, user, "init_a", frozen)
        r1.phase = "merged"
        add_document(db, r1, v_a, formula_only=True)
        materialize(db, r1, settings=client.app.state.settings, user_id=user)
        p1 = r1.proposal_id
    rev1 = data(client.get(f"{REVIEW}/items/{p1}"))
    edited = data(
        client.patch(
            f"{REVIEW}/items/{p1}/draft",
            json=dict(
                expected_revision=rev1["current_revision"],
                evidence_refs=["manual:review@v2"],
            ),
        )
    )
    commit(client, edited)
    frozen = freeze_sources(**publish(client, "proj_dw"))

    task_other = stage(
        client,
        f"\n统计范围。\n其他指标 = SUM(amount)\n{doc_other}\n## 补充\n",
        "proj_dw",
        "unrel.md",
    )
    v_other = confirm(client, client.app.state.settings, task_other)["version_id"]
    frozen = freeze_sources(**publish(client, "proj_dw"))
    with factory.begin() as db:
        r_other = _new_run(db, user, "init_other", frozen, target="其他指标")
        r_other.phase = "merged"
        add_document(db, r_other, v_other, formula="其他指标 = SUM(amount)", formula_only=True)
        materialize(db, r_other, settings=client.app.state.settings, user_id=user)
        p_other = r_other.proposal_id
    commit(client, data(client.get(f"{REVIEW}/items/{p_other}")))
    frozen = freeze_sources(**publish(client, "proj_dw"))

    task_c = stage(client, f"\n统计范围。\n{FORMULA}\n{doc_a}\n## 补充\n", "proj_dw", "third.md")
    v_c = confirm(client, client.app.state.settings, task_c)["version_id"]
    doc_note_skip = (
        f"\n统计范围。\n新指标 = SUM(amount)\n## 涉及表\n- {TABLE}\n## 粒度\n- EventID\n"
        f"{FIELD_LABELS}"
        "## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n"
        "| Category = 'A' | 必须执行 |\n| | 展示说明 |\n| | 补充说明 |\n"
    )
    task_ns = stage(client, doc_note_skip, "proj_dw", "skip_note.md")
    v_ns = confirm(client, client.app.state.settings, task_ns)["version_id"]
    frozen_c = freeze_sources(**publish(client, "proj_dw"))

    with factory.begin() as db:
        other_ver = db.get(ZoneADocumentVersion, v_other)
        other_doc_id = other_ver.doc_id
        other_digest = other_ver.snapshot_sha256

    zone_a_root = client.app.state.engine.get_execution_options()["zone_a_root"]
    bad_payload = zone_a_root / other_digest / "payload.json"
    bad_payload.chmod(0o640)
    bad_payload.write_bytes(b"corrupted")

    from semantica_agent.core.errors import AppError
    from semantica_agent.modules.documents.snapshots import preload_evidence

    with factory.begin() as db:
        with pytest.raises(AppError) as err:
            preload_evidence(db, "proj_dw", {other_doc_id})
        assert err.value.code == "A_EVIDENCE_STALE"

    with factory.begin() as db:
        run_worker = _new_run(db, user, "worker_freeze", frozen_c)
        run_worker.phase = "merged"
        add_document(db, run_worker, v_c, formula_only=True)
        db.flush()
        locked_worker = lock_run(db, run_worker.run_id, completing=True, preflight=True)
        assert locked_worker is not None
        assert not any(k[0] == other_doc_id for k in db.info["review_payloads"][2])
        created = materialize(db, locked_worker, settings=client.app.state.settings, user_id=user)
        assert created is not None
        assert created.evidence_refs == ["manual:review@v2"]
        assert {item["version_id"] for item in created.evidence_items} == {v_a, v_c}
        created_id = created.proposal_id
    approved_worker = data(decide(client, data(client.get(f"{REVIEW}/items/{created_id}"))))
    assert approved_worker["commit_status"] == "evidence_only"
    assert approved_worker["evidence_refs"] == ["manual:review@v2"]
    assert {item["version_id"] for item in approved_worker["evidence_items"]} == {v_a, v_c}

    with factory.begin() as db:
        run_ns = _new_run(db, user, "fresh_skip_topic", frozen_c, target="新指标")
        run_ns.phase = "merged"
        add_document(
            db,
            run_ns,
            v_ns,
            formula="新指标 = SUM(amount)",
            formula_only=False,
            extra=[("skip", "| | 展示说明 |\n| | 补充说明 |", "skip")],
        )
        db.flush()
        ns_rows = list(db.scalars(select(Evidence).filter_by(run_id=run_ns.run_id)))
        skip_row = next(r for r in ns_rows if "展示说明" in str(r.rules))
        skip_start = skip_row.anchor["start_line"]
        skip_end = skip_row.anchor["end_line"]
        req_line = skip_start - 1
        assert skip_end == skip_start + 1
        created_ns = materialize(db, run_ns, settings=client.app.state.settings, user_id=user)
        assert created_ns is not None, run_ns.blocker
        assert not created_ns.impact_summary.get("topic_evidence")
        frozen_lines = {s["start_line"] for s in created_ns.evidence_items}
        assert all(s["target_ref"].startswith("metric:") for s in created_ns.evidence_items)
        assert req_line in frozen_lines
        assert skip_start not in frozen_lines and skip_end not in frozen_lines
        for file_entry in created_ns.files:
            assert "展示说明" not in file_entry.yaml_content
            assert "补充说明" not in file_entry.yaml_content


def test_worker_preload_pending_same_name_variant_and_multitarget_manual_ref(warehouse, sources):
    from semantica_agent.core.errors import AppError
    from semantica_agent.modules.distillation.synthesis_locks import lock_run
    from semantica_agent.modules.documents.models import ZoneADocumentVersion
    from semantica_agent.modules.documents.snapshots import preload_evidence

    client, _, factory, _ = warehouse
    doc_a = (
        f"## 涉及表\n- {TABLE}\n## 粒度\n- EventID\n"
        "## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n| Category = 'A' | 必须执行 |\n"
    )
    doc_b = doc_a.replace("'A'", "'B'")
    doc_unbound = (
        "## 涉及表\n- demo.missing_table\n## 粒度\n- EventID\n"
        "## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n| Category = 'A' | 必须执行 |\n"
    )
    doc_unbound += FIELD_LABELS
    frozen, user, v_a = setup_release(warehouse, doc_a)
    with factory.begin() as db:
        r1 = _new_run(db, user, "v1_a", frozen)
        r1.phase = "merged"
        add_document(db, r1, v_a, formula_only=True)
        materialize(db, r1, settings=client.app.state.settings, user_id=user)
        p1 = r1.proposal_id
    rev1 = data(client.get(f"{REVIEW}/items/{p1}"))
    edited = data(
        client.patch(
            f"{REVIEW}/items/{p1}/draft",
            json=dict(
                expected_revision=rev1["current_revision"],
                evidence_refs=["manual:review@v2"],
            ),
        )
    )
    commit(client, edited)
    frozen = freeze_sources(**publish(client, "proj_dw"))

    task_b = stage(client, f"\n统计范围。\n{FORMULA}\n{doc_b}\n## 补充\n", "proj_dw", "var_b.md")
    v_b = confirm(client, client.app.state.settings, task_b)["version_id"]
    frozen = freeze_sources(**publish(client, "proj_dw"))
    with factory.begin() as db:
        rb = _new_run(db, user, "v1_b", frozen)
        rb.phase = "merged"
        add_document(db, rb, v_b, formula_only=True)
        materialize(db, rb, settings=client.app.state.settings, user_id=user)
        pb = rb.proposal_id
    commit(client, data(client.get(f"{REVIEW}/items/{pb}")))
    frozen = freeze_sources(**publish(client, "proj_dw"))

    task_u1 = stage(
        client,
        f"\n统计范围。\n待绑指标 = SUM(amount)\n{doc_unbound}\n## 补充\n",
        "proj_dw",
        "u1.md",
    )
    v_u1 = confirm(client, client.app.state.settings, task_u1)["version_id"]
    frozen = freeze_sources(**publish(client, "proj_dw"))
    with factory.begin() as db:
        ru1 = _new_run(db, user, "u1", frozen, target="待绑指标")
        ru1.phase = "merged"
        add_document(db, ru1, v_u1, formula="待绑指标 = SUM(amount)", formula_only=True)
        materialize(db, ru1, settings=client.app.state.settings, user_id=user)
        pu1 = ru1.proposal_id
    commit(client, data(client.get(f"{REVIEW}/items/{pu1}")))
    frozen = freeze_sources(**publish(client, "proj_dw"))

    task_c = stage(client, f"\n统计范围。\n{FORMULA}\n{doc_a}\n## 补充\n", "proj_dw", "var_c.md")
    v_c = confirm(client, client.app.state.settings, task_c)["version_id"]
    task_u2 = stage(
        client,
        f"\n统计范围。\n待绑指标 = SUM(amount)\n{doc_unbound}\n## 补充\n",
        "proj_dw",
        "u2.md",
    )
    v_u2 = confirm(client, client.app.state.settings, task_u2)["version_id"]
    task_new_u = stage(
        client,
        f"\n统计范围。\n跨文件新待绑 = SUM(amount)\n{doc_unbound}\n## 补充\n",
        "proj_dw",
        "u_new.md",
    )
    v_new_u = confirm(client, client.app.state.settings, task_new_u)["version_id"]
    frozen_all = freeze_sources(**publish(client, "proj_dw"))

    with factory.begin() as db:
        b_ver = db.get(ZoneADocumentVersion, v_b)
        b_doc_id = b_ver.doc_id
        b_digest = b_ver.snapshot_sha256

    zone_a_root = client.app.state.engine.get_execution_options()["zone_a_root"]
    bad_b = zone_a_root / b_digest / "payload.json"
    bad_b.chmod(0o640)
    bad_b.write_bytes(b"corrupted")
    with factory.begin() as db:
        with pytest.raises(AppError) as err:
            preload_evidence(db, "proj_dw", {b_doc_id})
        assert err.value.code == "A_EVIDENCE_STALE"

    with factory.begin() as db:
        r_multi_a = _new_run(db, user, "multi_freeze", frozen_all)
        r_multi_u = _new_run(db, user, "multi_freeze", frozen_all, target="待绑指标")
        r_multi_a.phase = r_multi_u.phase = "merged"
        add_document(db, r_multi_a, v_c, formula_only=True)
        add_document(db, r_multi_u, v_u2, formula="待绑指标 = SUM(amount)", formula_only=True)
        db.flush()
        locked = lock_run(db, r_multi_a.run_id, completing=True, preflight=True)
        assert locked is not None
        loaded_docs = {k[0] for k in db.info["review_payloads"][2]}
        assert b_doc_id not in loaded_docs
        assert db.get(ZoneADocumentVersion, v_u1).doc_id in loaded_docs
        assert db.get(ZoneADocumentVersion, v_a).doc_id in loaded_docs
        created = materialize(db, locked, settings=client.app.state.settings, user_id=user)
        assert created is not None
        assert created.evidence_refs == ["manual:review@v2"]
        assert {item["version_id"] for item in created.evidence_items} == {v_a, v_c, v_u1, v_u2}
        created_id = created.proposal_id
    approved = data(decide(client, data(client.get(f"{REVIEW}/items/{created_id}"))))
    assert approved["commit_status"] == "evidence_only"
    assert approved["evidence_refs"] == ["manual:review@v2"]

    from semantica_agent.modules.distillation import approved_evidence
    from semantica_agent.modules.distillation.sql_variant_admission import stable_variant_metric_ref
    from semantica_agent.modules.semantics.models import ZoneCFile

    expected_total_a_ref = stable_variant_metric_ref("统计", "合计", ["category = 'A'"])
    with factory.begin() as db:
        overlays = approved_evidence.successors(
            db, "proj_dw", approved_evidence.approvals(db, "proj_dw")
        )
        records = {}
        for zf in db.scalars(select(ZoneCFile).where(ZoneCFile.project_id == "proj_dw")):
            records.update(
                approved_evidence.ledger(db, "proj_dw", zf.file_path, zf.commit_sha, overlays)
            )
        manual_metric_owners = [
            ref
            for (ref, anchor), (_, srcs, _) in records.items()
            if anchor is None and ref.startswith("metric:") and "manual:review@v2" in srcs
        ]
        assert manual_metric_owners == [expected_total_a_ref]

    with factory.begin() as db:
        r_mix_a = _new_run(db, user, "cross_file_mix", frozen_all)
        r_mix_new = _new_run(db, user, "cross_file_mix", frozen_all, target="跨文件新待绑")
        r_mix_a.phase = r_mix_new.phase = "merged"
        add_document(db, r_mix_a, v_c, formula_only=True)
        add_document(
            db, r_mix_new, v_new_u, formula="跨文件新待绑 = SUM(amount)", formula_only=True
        )
        db.flush()
        locked_mix = lock_run(db, r_mix_a.run_id, completing=True, preflight=True)
        assert locked_mix is not None
        created_mix = materialize(db, locked_mix, settings=client.app.state.settings, user_id=user)
        assert created_mix is not None
        mix_id = created_mix.proposal_id
    commit(client, data(client.get(f"{REVIEW}/items/{mix_id}")))
    with factory.begin() as db:
        overlays_mix = approved_evidence.successors(
            db, "proj_dw", approved_evidence.approvals(db, "proj_dw")
        )
        records_mix = {}
        for zf in db.scalars(select(ZoneCFile).where(ZoneCFile.project_id == "proj_dw")):
            records_mix.update(
                approved_evidence.ledger(db, "proj_dw", zf.file_path, zf.commit_sha, overlays_mix)
            )
        manual_metric_owners_mix = [
            ref
            for (ref, anchor), (_, srcs, _) in records_mix.items()
            if anchor is None and ref.startswith("metric:") and "manual:review@v2" in srcs
        ]
        assert manual_metric_owners_mix == [expected_total_a_ref]
        expected_new_u_ref = stable_variant_metric_ref("统计", "跨文件新待绑", ["category = 'A'"])
        assert (expected_new_u_ref, None) in records_mix
        new_u_sources = records_mix[(expected_new_u_ref, None)][1]
        assert "manual:review@v2" not in new_u_sources
        assert any(isinstance(s, dict) and s.get("version_id") == v_new_u for s in new_u_sources)


def test_first_completion_scope_narrowing_and_reintroduced_manual_ref(warehouse, sources):
    from semantica_agent.modules.distillation import approved_evidence
    from semantica_agent.modules.distillation.evidence_identity import Rule
    from semantica_agent.modules.distillation.semantic_pipeline import _save
    from semantica_agent.modules.distillation.sql_variant_admission import stable_variant_metric_ref
    from semantica_agent.modules.documents.models import ZoneADocumentVersion
    from semantica_agent.modules.semantics.models import ZoneCFile

    client, _, factory, _ = warehouse
    doc_bound = (
        f"## 涉及表\n- {TABLE}\n## 粒度\n- EventID\n"
        "## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n| Category = 'A' | 必须执行 |\n"
    )
    doc_unbound = (
        "## 涉及表\n- demo.missing_table\n## 粒度\n- EventID\n"
        "## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n| Category = 'A' | 必须执行 |\n"
    )

    doc_unbound += FIELD_LABELS

    def _add_scoped(db, run, ver_id, formula, scope):
        ver = db.get(ZoneADocumentVersion, ver_id)
        line = ver.normalized_text.splitlines().index(formula) + 1
        rule = Rule(
            target=run.target,
            business_domain="统计",
            object="事件",
            applicable_scope=scope,
            effective_from=None,
            effective_to=None,
            statement_type="formula",
            assertion=formula,
            formula=formula,
            conditions=[],
            exceptions=[],
            grain="不适用",
            unit="元",
            precision="不适用",
        )
        key = semantic_fingerprint(rule)
        anchor = dict(
            project_id=run.project_id,
            doc_id=ver.doc_id,
            version_id=ver_id,
            parser_version=ver.parser_version,
            section_id=json.loads(ver.lines_json)[line - 1]["section_id"],
            start_line=line,
            end_line=line,
        )
        db.add(
            Evidence(
                run_id=run.run_id,
                fingerprint=evidence_fingerprint(anchor, formula),
                status="MERGED",
                required=True,
                anchor=anchor,
                mentions=[dict(mention_id=key)],
                reason="核实",
                rules=[
                    dict(
                        rule=rule.model_dump(),
                        fingerprint=key,
                        mention_ids=[key],
                        destination="metric_candidate",
                        status="MERGED",
                        reason="核实",
                    )
                ],
            )
        )
        return rule

    frozen, user, v_all = setup_release(warehouse, doc_bound)
    with factory.begin() as db:
        r_all = _new_run(db, user, "sc_all", frozen)
        r_all.phase = "merged"
        _add_scoped(db, r_all, v_all, FORMULA, "全渠道")
        materialize(db, r_all, settings=client.app.state.settings, user_id=user)
        p_all = r_all.proposal_id
    rev_all = data(client.get(f"{REVIEW}/items/{p_all}"))
    edited_all = data(
        client.patch(
            f"{REVIEW}/items/{p_all}/draft",
            json=dict(
                expected_revision=rev_all["current_revision"],
                evidence_refs=["manual:reintro@v1"],
            ),
        )
    )
    commit(client, edited_all)
    frozen = freeze_sources(**publish(client, "proj_dw"))

    t_ch = stage(client, f"\n统计范围。\n{FORMULA}\n{doc_bound}\n## 补充\n", "proj_dw", "ch.md")
    v_ch = confirm(client, client.app.state.settings, t_ch)["version_id"]
    frozen = freeze_sources(**publish(client, "proj_dw"))
    with factory.begin() as db:
        r_ch = _new_run(db, user, "sc_ch", frozen)
        r_ch.phase = "merged"
        _add_scoped(db, r_ch, v_ch, FORMULA, "渠道")
        materialize(db, r_ch, settings=client.app.state.settings, user_id=user)
        p_ch = r_ch.proposal_id
    commit(client, data(client.get(f"{REVIEW}/items/{p_ch}")))
    frozen = freeze_sources(**publish(client, "proj_dw"))

    t_tv1 = stage(
        client,
        f"\n统计范围。\nTotal_Value = SUM(amount)\n{doc_unbound}\n## 补充\n",
        "proj_dw",
        "tv1.md",
    )
    v_tv1 = confirm(client, client.app.state.settings, t_tv1)["version_id"]
    t_tv2 = stage(
        client,
        f"\n统计范围。\nTotal_Value = SUM(amount)\n{doc_unbound}\n## 补充\n",
        "proj_dw",
        "tv2.md",
    )
    v_tv2 = confirm(client, client.app.state.settings, t_tv2)["version_id"]
    frozen = freeze_sources(**publish(client, "proj_dw"))
    with factory.begin() as db:
        r_tv1 = _new_run(db, user, "tv_1", frozen, target="Total_Value")
        r_tv1.phase = "merged"
        _add_scoped(db, r_tv1, v_tv1, "Total_Value = SUM(amount)", "甲")
        materialize(db, r_tv1, settings=client.app.state.settings, user_id=user)
        p_tv1 = r_tv1.proposal_id
    commit(client, data(client.get(f"{REVIEW}/items/{p_tv1}")))
    frozen = freeze_sources(**publish(client, "proj_dw"))
    with factory.begin() as db:
        r_tv2 = _new_run(db, user, "tv_2", frozen, target="Total_Value")
        r_tv2.phase = "merged"
        _add_scoped(db, r_tv2, v_tv2, "Total_Value = SUM(amount)", "乙")
        materialize(db, r_tv2, settings=client.app.state.settings, user_id=user)
        p_tv2 = r_tv2.proposal_id
    commit(client, data(client.get(f"{REVIEW}/items/{p_tv2}")))
    frozen = freeze_sources(**publish(client, "proj_dw"))

    t_ch2 = stage(client, f"\n统计范围。\n{FORMULA}\n{doc_bound}\n## 补充\n", "proj_dw", "ch2.md")
    v_ch2 = confirm(client, client.app.state.settings, t_ch2)["version_id"]
    t_tv3 = stage(
        client,
        f"\n统计范围。\nTotal_Value = SUM(amount)\n{doc_unbound}\n## 补充\n",
        "proj_dw",
        "tv3.md",
    )
    v_tv3 = confirm(client, client.app.state.settings, t_tv3)["version_id"]
    frozen_next = freeze_sources(**publish(client, "proj_dw"))

    zone_a_root = client.app.state.engine.get_execution_options()["zone_a_root"]
    saved_payloads = []
    with factory.begin() as db:
        for bad_ver_id in (v_all, v_tv1):
            bad_ver = db.get(ZoneADocumentVersion, bad_ver_id)
            p = zone_a_root / bad_ver.snapshot_sha256 / "payload.json"
            saved_payloads.append((p, p.read_bytes()))
            p.chmod(0o640)
            p.write_bytes(b"corrupted")

    for target_name, ver_id, formula_text, scope_name in (
        ("合计", v_ch2, FORMULA, "渠道"),
        ("Total_Value", v_tv3, "Total_Value = SUM(amount)", "乙"),
    ):
        with factory.begin() as db:
            ver = db.get(ZoneADocumentVersion, ver_id)
            line = ver.normalized_text.splitlines().index(formula_text) + 1
            run = _new_run(
                db, user, f"first_complete_{target_name}", frozen_next, target=target_name
            )
            anchor = dict(
                project_id="proj_dw",
                doc_id=ver.doc_id,
                version_id=ver_id,
                parser_version=ver.parser_version,
                section_id=json.loads(ver.lines_json)[line - 1]["section_id"],
                start_line=line,
                end_line=line,
            )
            fp = evidence_fingerprint(anchor, formula_text)
            db.add(
                Evidence(
                    run_id=run.run_id,
                    fingerprint=fp,
                    status="PENDING",
                    required=True,
                    anchor=anchor,
                    mentions=[
                        dict(
                            mention_id=fp,
                            business_domain="统计",
                            applicable_scope=scope_name,
                            triage_category="DEFINITIONAL",
                            mention_role="formula",
                            statement_type="formula",
                        )
                    ],
                    reason="待提取",
                    rules=[],
                )
            )
            run_obj = run
        in_memory_rule = Rule(
            target=target_name,
            business_domain="统计",
            object="事件",
            applicable_scope=scope_name,
            effective_from=None,
            effective_to=None,
            statement_type="formula",
            assertion=formula_text,
            formula=formula_text,
            conditions=[],
            exceptions=[],
            grain="不适用",
            unit="元",
            precision="不适用",
        )
        saved = _save(
            client.app.state.engine,
            client.app.state.settings,
            run_obj,
            None,
            {fp: [in_memory_rule]},
            {},
            None,
            None,
        )
        assert saved.phase == "merged" and not saved.blocker

    for p, raw in saved_payloads:
        p.chmod(0o640)
        p.write_bytes(raw)

    # Retire a manual reference between two independent approvals that use it.
    for index, target, description, references in (
        (1, "新规则", "说明一。", ["manual:cycle@v1"]),
        (2, "新规则二", "说明二。", []),
        (3, "新规则三", "说明三。", ["manual:cycle@v1"]),
    ):
        if index > 1:
            freeze_sources(**publish(client, "proj_dw"))
        task = stage(client, f"\n业务规则。\n{description}\n", "proj_dw", f"re{index}.md")
        version_id = confirm(client, client.app.state.settings, task)["version_id"]
        current = freeze_sources(**publish(client, "proj_dw"))
        with factory.begin() as db:
            rule_run = _new_run(db, user, f"re_{index}", current, target=target)
            rule_run.phase = "merged"
            ver = db.get(ZoneADocumentVersion, version_id)
            definition = Rule(
                target=target,
                business_domain="统计",
                object="订单",
                applicable_scope="全部",
                effective_from=None,
                effective_to=None,
                statement_type="definition",
                assertion=description,
                formula=None,
                conditions=[],
                exceptions=[],
                grain="不适用",
                unit="不适用",
                precision="不适用",
            )
            anchor = dict(
                project_id="proj_dw",
                doc_id=ver.doc_id,
                version_id=version_id,
                parser_version=ver.parser_version,
                section_id=json.loads(ver.lines_json)[2]["section_id"],
                start_line=3,
                end_line=3,
            )
            key = semantic_fingerprint(definition)
            db.add(
                Evidence(
                    run_id=rule_run.run_id,
                    fingerprint=evidence_fingerprint(anchor, description),
                    status="MERGED",
                    required=True,
                    anchor=anchor,
                    mentions=[dict(mention_id=key)],
                    reason="核实",
                    rules=[
                        dict(
                            fingerprint=key,
                            mention_ids=[key],
                            rule=definition.model_dump(),
                            destination="rule",
                            status="MERGED",
                            reason="核实",
                        )
                    ],
                )
            )
            materialize(db, rule_run, settings=client.app.state.settings, user_id=user)
            proposal_id = rule_run.proposal_id
        revision = data(client.get(f"{REVIEW}/items/{proposal_id}"))
        edited = data(
            client.patch(
                f"{REVIEW}/items/{proposal_id}/draft",
                json=dict(
                    expected_revision=revision["current_revision"],
                    evidence_refs=references,
                ),
            )
        )
        commit(client, edited)

    with factory.begin() as db:
        overlays_re = approved_evidence.successors(
            db, "proj_dw", approved_evidence.approvals(db, "proj_dw")
        )
        records_re = {}
        for zf in db.scalars(select(ZoneCFile).where(ZoneCFile.project_id == "proj_dw")):
            records_re.update(
                approved_evidence.ledger(db, "proj_dw", zf.file_path, zf.commit_sha, overlays_re)
            )
        cycle_owners = [
            ref
            for (ref, anchor), (_, srcs, _) in records_re.items()
            if anchor is None and "manual:cycle@v1" in srcs
        ]
        assert (
            cycle_owners
            and stable_variant_metric_ref("统计", "合计", ["category = 'A'"]) not in cycle_owners
        )
