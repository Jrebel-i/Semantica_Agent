"""WT-14A public compiler and complete-tree acceptance tests."""

import hashlib
import json
from copy import deepcopy

import pytest
from native_air import MAPPING, MODEL, ONTOLOGY, air_docs, air_tree
from pydantic import ValidationError

from semantica_agent.core.errors import AppError
from semantica_agent.modules.distillation.evolution.compiler import (
    PatchFootprint,
    SemanticPatchCompiler,
    patches_non_interfering,
)
from semantica_agent.modules.distillation.evolution.semantic_diff import build_semantic_diff
from semantica_agent.modules.semantics.asset_operations import PatchIntent, apply_operation
from semantica_agent.modules.semantics.batch_validator import BaselineFileRecord
from semantica_agent.modules.semantics.candidate_tree import CandidateTree
from semantica_agent.modules.semantics.mapping_types import build_assets
from semantica_agent.modules.semantics.topics import parse_topic, sha
from semantica_agent.modules.semantics.validator import render_canonical_yaml

TOPIC = "knowledge/air/sales.md"
TEXT = "# 销售\r\n\r\n原文\r\n\r\n## 说明\r\n后文\r\n"


def test_isolated_overlay():
    docs = air_tree()
    original = deepcopy(docs)
    tree = CandidateTree.from_baseline_docs(docs, commit_sha="base")
    tree.read_doc(MODEL).clear()
    tree.mutate_doc(ONTOLOGY)["description"] = "测试"
    tree.all_docs()[ONTOLOGY].clear()
    tree.set_topic_markdown(TOPIC, TEXT, create=True)
    tree.set_topic_markdown(TOPIC, TEXT + "追加")
    assert tree.to_batch_changes()[0].operation == "create"
    tree.delete_doc(TOPIC)
    assert tree.dirty_paths() == (ONTOLOGY,)
    result = tree.validate()
    assert result.valid, result.issues
    assert result.base_commits == {ONTOLOGY: "base"}
    assert docs == original
    assert tree.read_doc(MODEL) == original[MODEL]
    with pytest.raises(AppError):
        tree.mutate_doc("../outside")


CODE = "concept:air__carrier_code"
SALES = "metric:air__net_sales_amt"
PROFIT = "metric:air__profit"
KNOWLEDGE = dict(ref="knowledge:air__sales", purpose="background")
CHECKS = {
    key: {"status": "verified"}
    for key in (
        "formula unit scope effective_window required_filters exceptions dependencies null_rounding"
    ).split()
}
ADD = dict(
    op="add_concept",
    file_path=ONTOLOGY,
    ref="concept:air__price",
    concept="Price",
    type="ValueType",
    extends=["Decimal"],
    display_name="价格",
    description="售票时的价格",
)
REVISE = dict(op="revise_concept", file_path=ONTOLOGY, ref=CODE, description="用于识别航司的编码")
RULE = dict(
    op="upsert_business_rule",
    file_path=ONTOLOGY,
    ref="rule:air__sales",
    display_name="售票范围",
    description="按售票日归集",
    scope="售票",
    concept_refs=[CODE],
)
SCENARIO = dict(
    op="update_scenario_members",
    file_path=ONTOLOGY,
    ref="scenario:air__sales",
    display_name="售票",
    description="出票分析",
    metric_groups=[dict(name="利润", metrics=[PROFIT])],
    overview_metrics=[PROFIT],
    concept_refs=[CODE],
)
PENDING = dict(
    op="declare_pending_metric",
    file_path=ONTOLOGY,
    ref="metric:air__cost",
    display_name="成本",
    business_formula="机票采购成本",
    pending_reason="缺少来源",
)
DATASET = dict(
    op="ensure_dataset",
    file_path=MODEL,
    dataset_name="costs",
    source="hive.air.costs",
    fields=[dict(name="cost", expression={"sql": "cost_amount"})],
    grain=["cost"],
)
FIELD = dict(
    op="ensure_logical_field",
    file_path=MODEL,
    dataset_name="sales",
    field_name="tax",
    column="tax_amt",
)
METRIC = dict(
    op="revise_metric", file_path=MODEL, dataset_name="sales", ref=SALES, display_name="净销售额"
)
DERIVED = dict(
    op="define_derived_metric",
    file_path=MODEL,
    ref="metric:air__twice",
    name="twice",
    expression={"sql": "AGG(sales.net_sales_amt) * 2"},
    depends_on_metrics=[SALES],
)
JOIN = dict(
    op="declare_relationship",
    file_path=MODEL,
    ref="join:air__ticket_terminal",
    name="ticket_terminal",
    from_dataset="tickets",
    to_dataset="terminals",
    from_columns=["terminal_id"],
    to_columns=["terminal_id"],
    partition_alignment={"from": "day_num", "to": "day_num"},
)
BIND = dict(
    op="bind_concept",
    file_path=MAPPING,
    ref="binding:air__sales_android",
    concept_ref="concept:channel__android_native_client",
    fields=["main_carrier"],
    dataset_name="sales",
    filter_predicate="os_type = 'ios'",
)
REMAP = dict(
    op="remap_physical_field",
    file_path=MODEL,
    dataset_name="sales",
    field_name="net_amount",
    expected_old_column="net_sales_amt",
    new_column="amount_new",
)
SEGMENT = dict(
    op="upsert_segment",
    file_path=MAPPING,
    ref="segment:air__positive",
    dataset_name="sales",
    filter_predicate="issued > 0",
    display_name="已出票",
)
REPLACE = dict(
    op="replace_topic_paragraph",
    file_path=TOPIC,
    section_anchor="p1",
    expected_section_sha256=sha("原文"),
    new_content="修订",
)
ATTACH = dict(
    op="attach_knowledge_reference", file_path=ONTOLOGY, target_ref=CODE, knowledge_ref=KNOWLEDGE
)
PROMOTE = dict(
    op="promote_pending_metric",
    ontology_file_path=ONTOLOGY,
    semantic_model_file_path=MODEL,
    ref=PROFIT,
    target_scope="derived",
    metric_name="profit",
    expression={"sql": "AGG(sales.net_sales_amt)"},
    depends_on_metrics=[SALES],
    equivalence_checks=CHECKS,
)


@pytest.fixture
def baseline():
    docs = air_tree()
    docs[ONTOLOGY]["annotations"] = dict(
        semantica=dict(
            schema_version=1,
            pending_metrics=[
                dict(
                    ref=PROFIT,
                    display_name="利润",
                    business_formula="销售收入扣减成本",
                    pending_reason="待确认",
                    depends_on_metrics=[SALES],
                    unit="元",
                    knowledge_refs=[KNOWLEDGE],
                )
            ],
        )
    )
    docs[TOPIC] = parse_topic(TOPIC, TEXT)
    raw = air_docs() | {ONTOLOGY: render_canonical_yaml(docs[ONTOLOGY]), TOPIC: TEXT}
    return {p: BaselineFileRecord(p, raw[p], "base", d) for p, d in docs.items()}


def compile_patch(baseline, *ops, authorized_targets=None, **kwargs):
    intent = PatchIntent(operations=list(ops), authorized_targets=authorized_targets)
    return SemanticPatchCompiler().compile(baseline, intent, **kwargs)


def prepared(result, path):
    return next(f.structured_doc for f in result.validation.prepared_files if f.file_path == path)


@pytest.mark.parametrize(
    ("op", "kind", "ref"),
    [
        (ADD, "concept", ADD["ref"]),
        (REVISE, "concept", CODE),
        (RULE, "rule", RULE["ref"]),
        (SCENARIO, "scenario", SCENARIO["ref"]),
        (PENDING, "pending_metric", PENDING["ref"]),
        (DATASET, "dataset_field", "dataset:air.costs"),
        (FIELD, "dataset_field", "field:air.sales.tax"),
        (METRIC, "metric", SALES),
        (DERIVED, "metric", DERIVED["ref"]),
        (JOIN, "join", JOIN["ref"]),
        (BIND, "binding", BIND["ref"]),
        (REMAP, "dataset_field", "field:air.sales.net_amount"),
        (SEGMENT, "segment", SEGMENT["ref"]),
        (REPLACE, "knowledge", KNOWLEDGE["ref"]),
        (ATTACH, "concept", CODE),
        (PROMOTE, "pending_metric", PROFIT),
    ],
    ids=lambda x: x["op"] if isinstance(x, dict) else x,
)
def test_typed_operations(baseline, op, kind, ref):
    original = deepcopy(baseline)
    result = compile_patch(baseline, op)
    assert result.valid, result.issues
    assert baseline == original
    paths = {op["file_path"]} if "file_path" in op else {ONTOLOGY, MODEL}
    assert result.footprint.file_set == paths
    assert ref in result.footprint.write_set
    if ONTOLOGY in paths:
        assert (
            prepared(result, ONTOLOGY)["ontology"][
                1 : len(original[ONTOLOGY].structured_doc["ontology"])
            ]
            == original[ONTOLOGY].structured_doc["ontology"][1:]
        )
    if MODEL in paths:
        assert (
            prepared(result, MODEL)["datasets"][1:3]
            == original[MODEL].structured_doc["datasets"][1:3]
        )
    if MAPPING in paths:
        assert (
            prepared(result, MAPPING)["concept_mappings"][1:]
            == original[MAPPING].structured_doc["concept_mappings"][1:]
        )
    bundle = result.semantic_diff
    assert (kind, ref) in {(i["kind"], i["ref"]) for i in bundle.semantic_diffs}
    for item in bundle.semantic_diffs:
        path = item["file_path"]
        digest = next(
            f.content_sha256 for f in result.validation.prepared_files if f.file_path == path
        )
        assert item["field_diffs"]
        for diff in item["field_diffs"]:
            assert diff["editor_target"] == dict(
                file_path=path, ref=item["ref"], field=diff["field"], file_sha256=digest
            )
    facts = bundle.semantic_diff_facts
    assert facts["risk_policy_version"] == "v1"
    assert (
        bundle.facts_sha256
        == hashlib.sha256(
            json.dumps(facts, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
    )
    assert not any(
        k in json.dumps(facts, ensure_ascii=False)
        for k in ("summary", "label", "修订", "显示名称", "editor_target")
    )


@pytest.mark.parametrize(
    "op",
    [
        dict(ADD, yaml_content="x"),
        dict(METRIC, filter_predicate="x"),
        dict(METRIC, depends_on_metrics=[]),
        dict(DERIVED, required_filters=[]),
        dict(DERIVED, metric_variants=[]),
        dict(BIND, required_filters=[]),
        dict(SEGMENT, required_filters=[]),
        dict(PROMOTE, metric_variants=[dict(name="非法", sql="SUM(issued)")]),
        dict(PROMOTE, required_filters=["issued > 0"]),
        dict(PROMOTE, target_scope="dataset", dataset_name="sales"),
        dict(PROMOTE, dataset_name="sales"),
        dict(PENDING, business_formula="select a from b"),
        dict(SCENARIO, ref="bad"),
        dict(REVISE, description=None),
        dict(REPLACE, expected_section_sha256=None),
        dict(FIELD, column="a+b"),
    ],
)
def test_closed_operations(op):
    with pytest.raises(ValidationError):
        PatchIntent(operations=[op])


def test_closed_intent():
    with pytest.raises(ValidationError):
        PatchIntent(operations=[ADD], yaml="free")
    with pytest.raises(ValidationError):
        PatchIntent(operations=[])


@pytest.mark.parametrize(
    ("op", "options", "code"),
    [
        (dict(FIELD, field_name="net_amount"), {}, "REMAP_REQUIRED"),
        (dict(REMAP, expected_old_column="wrong"), {}, "PHYSICAL_COLUMN_DRIFT"),
        (dict(REMAP, new_column="net_sales_amt"), {}, "PATCH_NO_CHANGE"),
        (
            dict(ADD, file_path="ontology/draft_a1b2c3d4.ontology.yaml"),
            {},
            "DRAFT_PLACEHOLDER_FORBIDDEN",
        ),
        (dict(ADD, concept="CarrierCode"), {}, "SEMANTIC_ASSET_ALREADY_EXISTS"),
        (dict(REPLACE, expected_section_sha256="0" * 64), {}, "TOPIC_SECTION_DRIFT"),
        (dict(PROMOTE, ref="metric:air__missing"), {}, "PENDING_METRIC_NOT_FOUND"),
        (PROMOTE, dict(allowed_file_paths={ONTOLOGY}), "PATCH_UNAUTHORIZED_PATH"),
        (
            REVISE,
            dict(allowed_targets=set(), authorized_targets=[CODE]),
            "PATCH_UNAUTHORIZED_TARGET",
        ),
        (REVISE, dict(allowed_targets={CODE}, authorized_targets=[]), "PATCH_UNAUTHORIZED_TARGET"),
        (ATTACH, dict(allowed_targets=set()), "PATCH_UNAUTHORIZED_TARGET"),
        (
            ADD,
            dict(allowed_new_refs=set(), authorized_targets=[ADD["ref"]]),
            "PATCH_UNAUTHORIZED_TARGET",
        ),
        (
            PROMOTE,
            dict(allowed_targets=set(), allowed_new_refs={PROFIT}),
            "PATCH_UNAUTHORIZED_TARGET",
        ),
        (DATASET, dict(allowed_new_refs={"dataset:air.costs"}), "PATCH_UNAUTHORIZED_TARGET"),
    ],
)
def test_security_boundaries(baseline, op, options, code):
    with pytest.raises(AppError) as caught:
        compile_patch(baseline, op, **options)
    assert caught.value.code == code


def test_promotion_and_dependency_guard(baseline):
    result = compile_patch(baseline, PROMOTE)
    assert result.valid, result.issues
    assert prepared(result, ONTOLOGY)["annotations"]["semantica"]["pending_metrics"] == []
    metric = prepared(result, MODEL)["metrics"][-1]
    data = metric["nonportable_extensions"][0]["data"]
    assert (
        metric["display_name"],
        data["unit"],
        data["knowledge_refs"],
        data["depends_on_metrics"],
    ) == ("利润", "元", [KNOWLEDGE], [SALES])
    (item,) = result.semantic_diff.semantic_diffs
    assert (
        item["kind"],
        item["change"],
        item["ref"],
        item["equivalence_checks"],
        item["risk_level"],
    ) == ("pending_metric", "promoted", PROFIT, CHECKS, "L2")
    for checks in (None, dict(CHECKS, unit={"status": "unverified"})):
        bundle = compile_patch(baseline, dict(PROMOTE, equivalence_checks=checks)).semantic_diff
        assert bundle.risk_level == "L3" and "promotion_equivalence_unverified" in bundle.risk_flags
    bad = compile_patch(
        baseline,
        dict(
            PROMOTE,
            depends_on_metrics=["metric:air__refund_ticket_cnt"],
            expression={"sql": "AGG(sales.refund_ticket_cnt)"},
        ),
    )
    assert not bad.valid and bad.issues[0].code == "METRIC_DEPENDENCY_CHANGED"


def test_topic_alignment_and_drift(baseline):
    result = compile_patch(baseline, REPLACE)
    assert prepared(result, TOPIC)["markdown"] == TEXT.replace("原文", "修订")
    (section,) = result.semantic_diff.semantic_diffs[0]["topic_sections"]
    assert (
        section["before_section"]["text"] == "原文" and section["after_section"]["text"] == "修订"
    )
    assert section["before_content_sha256"] == sha("原文") and section[
        "after_content_sha256"
    ] == sha("修订")
    shifted = compile_patch(baseline, dict(REPLACE, new_content="前置\n\n原文"))
    changes = shifted.semantic_diff.semantic_diff_facts["items"][0]["topic_section_changes"]
    assert changes[0]["change"] == "added"
    assert changes[1] == dict(
        change="modified",
        before_anchor="p1",
        after_anchor="p2",
        before_sha256=sha("原文"),
        after_sha256=sha("原文"),
    )
    with pytest.raises(AppError) as caught:
        compile_patch(baseline, dict(REPLACE, new_content="前置\n\n原文"), REPLACE)
    assert caught.value.code == "TOPIC_SECTION_DRIFT"


def test_cross_dependency_in_both_orders(baseline):
    other = "ontology/dashboard.ontology.yaml"
    create = dict(ADD, file_path=other, create_file=True, ontology_name="Dashboard")
    a = compile_patch(baseline, PROMOTE).footprint
    b = compile_patch(baseline, create, dict(SCENARIO, file_path=other)).footprint
    assert not a.file_set & b.file_set
    assert a.write_set & b.read_set == {PROFIT}
    for x, y in [(a, b), (b, a)]:
        result = patches_non_interfering(x, y)
        assert not result.compatible and result.code == "GROUP_CROSS_DEPENDENCY"
        assert result.cross_dependencies == (PROFIT,)
    c = compile_patch(baseline, REVISE).footprint
    d = compile_patch(baseline, ADD).footprint
    assert patches_non_interfering(c, d).code == "FILE_OVERLAP"
    assert patches_non_interfering(c, c).code == "WRITE_WRITE_CONFLICT"
    assert patches_non_interfering(c, compile_patch(baseline, FIELD).footprint).compatible
    mixed = PatchFootprint(c.file_set, c.write_set | {"other"}, frozenset({CODE}))
    result = patches_non_interfering(c, mixed)
    assert (
        result.code == "GROUP_CROSS_DEPENDENCY"
        and result.overlapping_files == (ONTOLOGY,)
        and result.overlapping_writes == (CODE,)
    )


def test_stable_facts_evidence_and_risk(baseline):
    # D1 requires no reverse dependencies. CarrierCode feeds existing dimensions.
    assert compile_patch(baseline, REVISE).semantic_diff.risk_level == "L3"
    created = compile_patch({}, dict(ADD, create_file=True, ontology_name="air"))
    (file,) = created.validation.prepared_files
    isolated = {
        ONTOLOGY: BaselineFileRecord(ONTOLOGY, file.yaml_content, "base", file.structured_doc)
    }
    edit = dict(REVISE, ref=ADD["ref"], description="  " + ADD["description"])
    assert compile_patch(isolated, edit).semantic_diff.risk_level == "L0"
    assert (
        compile_patch(isolated, dict(edit, description="调整口径")).semantic_diff.risk_level == "L1"
    )
    edit = dict(METRIC, ref="metric:air__net_ticket_cnt", display_name="新名称")
    bundle = compile_patch(baseline, dict(METRIC, required_filters=[])).semantic_diff
    assert bundle.risk_level == "L3" and "removed_required_filters" in bundle.risk_flags
    assert bundle.semantic_diff_facts["items"][0]["removed_required_filters"] == [
        "day_num BETWEEN :start_day AND :end_day"
    ]
    a = compile_patch(baseline, edit, METRIC).semantic_diff
    b = compile_patch(baseline, METRIC, edit).semantic_diff
    assert a.facts_sha256 == b.facts_sha256 and a.risk_level == "L1"


def test_failed_promotion_preserves_pending(baseline):
    tree = CandidateTree(baseline)
    op = PatchIntent(operations=[dict(PROMOTE, metric_name="refund_ticket_ratio")]).operations[0]
    with pytest.raises(AppError):
        apply_operation(tree, op)
    assert tree.read_doc(ONTOLOGY) == baseline[ONTOLOGY].structured_doc
    assert not tree.dirty_paths()


def test_invalid_peer_and_inconsistent_formula_return_issues(baseline):
    bad = compile_patch(baseline, dict(PROMOTE, depends_on_metrics=[]))
    assert not bad.valid
    assert "METRIC_DEPENDENCY_CHANGED" in {issue.code for issue in bad.issues}
    baseline[MODEL].structured_doc["datasets"][0]["fields"][0]["expression"]["sql"] = None
    invalid = compile_patch(baseline, REVISE)
    assert not invalid.valid and invalid.issues[0].code == "SEMANTIC_SCHEMA_VIOLATION"
    assert not invalid.validation.prepared_files


def test_scenarios_preserve_unspecified_fields_and_siblings(baseline):
    sibling = dict(SCENARIO, ref="scenario:air__second")
    patch = dict(
        op=SCENARIO["op"],
        ref=SCENARIO["ref"],
        file_path=ONTOLOGY,
        mode="update",
        overview_metrics=[],
        concept_refs=[],
    )
    result = compile_patch(baseline, RULE, SCENARIO, sibling, patch)
    assert result.valid, result.issues
    root = prepared(result, ONTOLOGY)["annotations"]["semantica"]
    first, second = root["scenarios"]
    assert first["metric_groups"] == second["metric_groups"] == SCENARIO["metric_groups"]
    assert first["overview_metrics"] == first["concept_refs"] == []
    assert second["overview_metrics"] == [PROFIT] and second["concept_refs"] == [CODE]
    assert root["rules"][0]["ref"] == RULE["ref"]
    assert {CODE, PROFIT} <= result.footprint.read_set


def test_new_documents_and_dataset_promotion(baseline):
    path = "semantic_models/cost.semantic_model.yaml"
    mapping = "mappings/cost.mapping.yaml"
    dataset = dict(DATASET, create_file=True, file_path=path, model_name="cost")
    segment = dict(
        SEGMENT,
        file_path=mapping,
        create_file=True,
        mapping_name="cost_map",
        ontology_name="air",
        semantic_model_name="cost",
        dataset_name="costs",
        filter_predicate="cost > 0",
    )
    promote = dict(
        PROMOTE,
        target_scope="dataset",
        dataset_name="costs",
        semantic_model_file_path=path,
        ref=PENDING["ref"],
        metric_name="cost_total",
        expression={"sql": "SUM(cost)"},
    )
    del promote["depends_on_metrics"]
    advance(baseline, PENDING)
    result = compile_patch(baseline, dataset, segment, promote)
    assert result.valid, result.issues
    assert prepared(result, path)["datasets"][0]["metrics"][0]["name"] == "cost_total"
    assert {f.file_path for f in result.validation.prepared_files if f.operation == "create"} == {
        path,
        mapping,
    }
    assert {
        "mapping:air.cost",
        "dataset:cost.costs",
        "field:cost.costs.cost",
    } <= result.footprint.write_set


def test_topic_modes_and_idempotent_attachment(baseline):
    append = dict(
        op=REPLACE["op"],
        file_path=TOPIC,
        mode="append_section",
        heading="补充",
        new_content="正文",
        expected_file_sha256=sha(TEXT),
    )
    result = compile_patch(baseline, append, ATTACH, ATTACH)
    assert result.valid, result.issues
    assert prepared(result, TOPIC)["markdown"].startswith(TEXT)
    assert prepared(result, TOPIC)["sections"][-1]["heading_path"] == ["销售", "补充"]
    assert prepared(result, ONTOLOGY)["ontology"][0]["annotations"]["semantica"][
        "knowledge_refs"
    ] == [KNOWLEDGE]
    with pytest.raises(AppError) as err:
        compile_patch(baseline, dict(append, expected_file_sha256="0" * 64))
    assert err.value.code == "TOPIC_FILE_DRIFT"
    create = dict(op=REPLACE["op"], file_path=TOPIC, mode="create_topic", new_content=TEXT)
    assert compile_patch({}, create).valid
    for bad in ["# 标题\n<script>", "---\n# 标题\n正文", "# 标题\na_zone/secret"]:
        with pytest.raises(AppError):
            compile_patch({}, dict(create, new_content=bad))


def test_old_and_new_binding_sources_and_exact_replacement(baseline):
    result = compile_patch(baseline, BIND)
    assert result.valid
    assert {
        "field:air.sales.os_type",
        "field:air.sales.main_carrier",
        BIND["concept_ref"],
        "mapping:air.air",
        "dataset:air.sales",
    } <= result.footprint.read_set
    assert prepared(result, MAPPING)["concept_mappings"][0]["object_mappings"] == [
        {"expression": "sales.main_carrier"},
        {"expression": "terminals.os"},
    ]
    assert "binding_filter_changed" in result.semantic_diff.risk_flags


def test_dataset_merge_and_risk_flags(baseline):
    sales = baseline[MODEL].structured_doc["datasets"][0]
    change = dict(DATASET, dataset_name="sales", source=sales["source"], grain=["day_num"])
    result = compile_patch(
        baseline, change, dict(METRIC, expression={"sql": "SUM(issued)"}), REMAP, JOIN
    )
    assert result.valid, result.issues
    assert {
        "grain_changed",
        "formula_changed",
        "physical_column_remapped",
        "join_changed",
        "downstream_metrics_affected",
    } <= set(result.semantic_diff.risk_flags)
    assert prepared(result, MODEL)["datasets"][0]["fields"][-1]["name"] == "cost"
    with pytest.raises(AppError) as err:
        compile_patch(baseline, dict(change, source="hive.wrong.table"))
    assert err.value.code == "DATASET_SOURCE_MISMATCH"


def test_stale_equivalence_cannot_cover_later_formula_edit(baseline):
    result = compile_patch(baseline, PROMOTE, dict(DERIVED, ref=PROFIT, name="profit"))
    assert result.valid, result.issues
    assert "promotion_equivalence_unverified" in result.semantic_diff.risk_flags


def advance(baseline, *ops):
    result = compile_patch(baseline, *ops)
    assert result.valid, result.issues
    for f in result.validation.prepared_files:
        baseline[f.file_path] = BaselineFileRecord(
            f.file_path, f.yaml_content, "next", f.structured_doc
        )


def single(op):
    return PatchIntent(operations=[op]).operations[0]


def test_validation_and_lookup_are_isolated(baseline):
    original = deepcopy(baseline)
    tree = CandidateTree(baseline)
    tree.find_ontology_by_name("air").clear()
    assert tree.find_ontology_by_name("missing") is None
    apply_operation(tree, single(PROMOTE))
    snapshot = tree.all_docs()
    summary = tree.validate().impact_summary
    summary["promotions"][PROFIT]["knowledge_refs"][0]["ref"] = "changed"
    summary["promotions"][PROFIT]["depends_on_metrics"].clear()
    assert baseline == original and snapshot == tree.all_docs()
    assert tree.find_ontology_by_name("air") == snapshot[ONTOLOGY]


@pytest.mark.parametrize("op", [BIND, SEGMENT, METRIC])
def test_keyword_filter_dependency(baseline, op):
    advance(baseline, dict(FIELD, field_name="date", column="date_key"))
    a = compile_patch(baseline, dict(REMAP, field_name="date", expected_old_column="date_key"))
    key = "field:air.sales.date"
    patch = (
        dict(op, required_filters=["date > 0"])
        if op == METRIC
        else dict(op, filter_predicate="date > 0")
    )
    b = compile_patch(baseline, patch)
    assert a.valid and b.valid, (a.issues, b.issues)
    assert key in b.footprint.read_set
    assert patches_non_interfering(a.footprint, b.footprint).code == "GROUP_CROSS_DEPENDENCY"
    advance(baseline, patch)
    removed = compile_patch(baseline, op if op != METRIC else dict(op, required_filters=[]))
    assert removed.valid and key in removed.footprint.read_set


def test_transitive_reads(baseline):
    scenario = dict(
        SCENARIO,
        metric_groups=[dict(name="销售", metrics=[SALES])],
        overview_metrics=[],
        concept_refs=[],
    )
    b = compile_patch(baseline, scenario)
    assert b.valid, b.issues
    assert {
        "field:air.sales.net_amount",
        "binding:air__sales_plating",
        CODE,
    } <= b.footprint.read_set
    assert (
        patches_non_interfering(compile_patch(baseline, REMAP).footprint, b.footprint).code
        == "GROUP_CROSS_DEPENDENCY"
    )
    metric = dict(
        METRIC,
        dataset_name="tickets",
        name="ticket_total",
        ref="metric:air__ticket_total",
        expression={"sql": "COUNT(ticket_no)"},
        supported_dimensions=[BIND["concept_ref"]],
    )
    advance(baseline, metric)
    derived = dict(
        DERIVED, expression={"sql": "AGG(tickets.ticket_total)"}, depends_on_metrics=[metric["ref"]]
    )
    result = compile_patch(baseline, derived)
    assert result.valid, result.issues
    assert {
        JOIN["ref"],
        "binding:air__terminal_android",
        "field:air.terminals.os",
    } <= result.footprint.read_set
    assert (
        patches_non_interfering(result.footprint, compile_patch(baseline, JOIN).footprint).code
        == "GROUP_CROSS_DEPENDENCY"
    )


@pytest.mark.parametrize(
    "op",
    [
        DERIVED,
        dict(METRIC, name="extra", ref="metric:air__extra", expression={"sql": "SUM(issued)"}),
    ],
)
def test_history_promotion(baseline, op):
    old = dict(
        ref=op["ref"],
        display_name="历史",
        business_formula="原口径",
        pending_reason="缺少来源",
        depends_on_metrics=op.get("depends_on_metrics", []),
    )
    result = compile_patch(baseline, op, pending_history=lambda refs: {op["ref"]: old})
    assert result.valid, result.issues
    (item,) = result.semantic_diff.semantic_diffs
    assert (item["kind"], item["change"], item["risk_level"]) == (
        "pending_metric",
        "promoted",
        "L3",
    )
    assert "promotion_equivalence_unverified" in item["risk_flags"]
    assert result.semantic_diff.semantic_diff_facts["items"][0]["before_sha256"] == sha(
        json.dumps(old, sort_keys=True, separators=(",", ":"))
    )


def test_promotion_cannot_override_reviewed_definition(baseline):
    with pytest.raises(AppError) as err:
        compile_patch(baseline, dict(PENDING, ref=PROFIT, unit="美元"), PROMOTE)
    assert err.value.code == "PROMOTION_MUTATED_PENDING"
    result = compile_patch(baseline, dict(PROMOTE, unit="美元"))
    assert result.valid and result.semantic_diff.risk_level == "L3"
    assert "promotion_equivalence_unverified" in result.semantic_diff.risk_flags


@pytest.mark.parametrize("prior", [False, True])
def test_atomic_failure(baseline, prior):
    tree = CandidateTree(baseline)
    if prior:
        apply_operation(tree, single(FIELD))
    before = tree.all_docs(), tree.dirty_paths()
    dataset = dict(
        DATASET,
        dataset_name="sales",
        source=before[0][MODEL]["datasets"][0]["source"],
        fields=[*DATASET["fields"], dict(name="net_amount", expression={"sql": "other"})],
    )
    for op, code in [
        (dataset, "REMAP_REQUIRED"),
        (dict(PROMOTE, depends_on_metrics=[]), "METRIC_DEPENDENCY_CHANGED"),
    ]:
        with pytest.raises(AppError) as err:
            apply_operation(tree, single(op))
        assert err.value.code == code
        assert (tree.all_docs(), tree.dirty_paths()) == before


def test_d1_needs_full_context(baseline):
    advance(baseline, ADD, SCENARIO)
    edit = dict(REVISE, ref=ADD["ref"], description=" " + ADD["description"])
    physical = compile_patch(baseline, edit)
    assert physical.validation.impact_summary["review_dependencies"][0]["physical"]
    assert physical.semantic_diff.risk_level == "L1"
    other = "ontology/isolated.ontology.yaml"
    advance(
        baseline,
        dict(
            ADD,
            ref="concept:air__isolated",
            file_path=other,
            create_file=True,
            ontology_name="isolated",
        ),
    )
    edit.update(ref="concept:air__isolated", file_path=other)
    result = compile_patch(baseline, edit, dict(REPLACE, new_content="原文"))
    assert result.valid and result.semantic_diff.risk_level == "L1"
    a = {other: baseline[other].structured_doc}
    b = {other: prepared(result, other)}
    diff = build_semantic_diff(build_assets(a), build_assets(b), file_hashes={other: "0" * 64})
    assert diff.risk_level == "L1"


EVIDENCE = dict(
    evidence_id="a", ref=CODE, file_path=ONTOLOGY, display_name="标签", after_sha256="1" * 64
)


def test_evidence_stable_and_separate(baseline):
    compiler = SemanticPatchCompiler()
    second = dict(EVIDENCE, evidence_id="b")
    a = compiler.compile_evidence_only(
        baseline, [second, EVIDENCE], allowed_targets={CODE}, allowed_file_paths={ONTOLOGY}
    )
    b = compiler.compile_evidence_only(baseline, [dict(EVIDENCE, display_name="新标签"), second])
    assert a.valid and not a.footprint.file_set and not a.validation.prepared_files
    assert a.semantic_diff.facts_sha256 == b.semantic_diff.facts_sha256
    assert a.semantic_diff.risk_level == "L1"
    facts = a.semantic_diff.semantic_diff_facts
    assert [f["evidence_id"] for f in facts["items"]] == ["a", "b"]
    assert "标签" not in json.dumps(facts, ensure_ascii=False)
    with pytest.raises(AppError) as err:
        compile_patch(baseline, REVISE, evidence_only_entries=[EVIDENCE])
    assert err.value.code == "EVIDENCE_ONLY_MIXED_FORBIDDEN"


@pytest.mark.parametrize(
    ("entries", "options"),
    [
        ([dict(EVIDENCE, file_path="../bad")], {}),
        ([dict(EVIDENCE, ref="concept:air__bad")], {}),
        ([dict(EVIDENCE, file_path=MODEL)], {}),
        ([EVIDENCE], dict(allowed_targets=set())),
        ([EVIDENCE], dict(allowed_file_paths=set())),
        ([EVIDENCE, EVIDENCE], {}),
        ([dict(EVIDENCE, extra=True)], {}),
        ([dict(EVIDENCE, evidence_id=" ")], {}),
        ([dict(EVIDENCE, after_sha256="bad")], {}),
    ],
)
def test_evidence_rejected(baseline, entries, options):
    with pytest.raises(AppError):
        SemanticPatchCompiler().compile_evidence_only(baseline, entries, **options)


def test_damaged_authorized_baseline(baseline):
    baseline[MODEL].structured_doc["datasets"][0]["fields"][0]["expression"]["sql"] = None
    result = compile_patch(baseline, METRIC, allowed_targets={SALES})
    assert not result.valid and result.issues[0].code == "SEMANTIC_SCHEMA_VIOLATION"


def test_malformed_scope_during_target_lookup(baseline):
    baseline[MODEL].structured_doc["datasets"][0]["metrics"][0]["nonportable_extensions"] = []
    result = compile_patch(baseline, METRIC, allowed_targets={SALES})
    assert not result.valid and result.issues[0].file_path == MODEL
    assert result.issues[0].code == "SEMANTIC_SCHEMA_VIOLATION"


def test_unresolved_dependency_blocks_writers():
    missing = "unresolved:metric:air__twice"
    reader = PatchFootprint(frozenset(), frozenset(), frozenset({missing}))
    writer = PatchFootprint(frozenset(), frozenset({JOIN["ref"]}), frozenset())
    assert patches_non_interfering(reader, writer).cross_dependencies == (missing,)
    assert patches_non_interfering(writer, reader).code == "GROUP_CROSS_DEPENDENCY"


def test_direct_promotion_uses_original_pending(baseline):
    tree = CandidateTree(baseline)
    apply_operation(
        tree, single(dict(PENDING, ref=PROFIT, unit="美元", depends_on_metrics=[SALES]))
    )
    before = tree.all_docs()
    with pytest.raises(AppError) as caught:
        apply_operation(tree, single(PROMOTE))
    assert caught.value.code == "PROMOTION_MUTATED_PENDING" and tree.all_docs() == before


def test_server_checks_dependencies_even_with_verified_claims(baseline):
    result = compile_patch(baseline, PROMOTE)
    assets = build_assets({MODEL: prepared(result, MODEL)}, include_yaml=False)
    pending = dict(result.validation.impact_summary["promotions"][PROFIT], depends_on_metrics=[])
    bundle = build_semantic_diff(
        {},
        {PROFIT: assets[PROFIT]},
        file_hashes={MODEL: "0" * 64},
        promotions={PROFIT: pending},
        promotion_checks={PROFIT: CHECKS},
    )
    assert bundle.risk_level == "L3" and "promotion_equivalence_unverified" in bundle.risk_flags


def test_d1_checks_full_document_even_if_assets_are_unchanged():
    baseline = {}
    advance(baseline, dict(ADD, create_file=True, ontology_name="air"))
    result = compile_patch(
        baseline, dict(REVISE, ref=ADD["ref"], description=" " + ADD["description"])
    )
    assert result.semantic_diff.risk_level == "L0"
    old = {ONTOLOGY: baseline[ONTOLOGY].structured_doc}
    new = {ONTOLOGY: dict(prepared(result, ONTOLOGY), description="额外变更")}
    diff = build_semantic_diff(
        build_assets(old),
        build_assets(new),
        file_hashes={ONTOLOGY: "0" * 64},
        baseline_docs=old,
        candidate_docs=new,
        validation=result.validation,
    )
    assert diff.risk_level == "L1"


def test_promotion_json_round_trip():
    for op in (
        PROMOTE,
        dict(PROMOTE, target_scope="dataset", dataset_name="sales", depends_on_metrics=[]),
    ):
        intent = PatchIntent(operations=[op])
        assert PatchIntent.model_validate_json(intent.model_dump_json()) == intent


def test_duplicate_topic_content_and_headings(baseline):
    raw = "# 口径\n## 甲\n重复\n## 乙\n重复"
    baseline[TOPIC] = BaselineFileRecord(TOPIC, raw, "base", parse_topic(TOPIC, raw))
    edit = dict(REPLACE, expected_section_sha256=sha("重复"))
    with pytest.raises(AppError) as err:
        compile_patch(baseline, edit)
    assert err.value.code == "TOPIC_AMBIGUOUS_SECTION"
    result = compile_patch(baseline, dict(edit, expected_file_sha256=sha(raw)))
    assert result.valid and prepared(result, TOPIC)["markdown"] == raw.replace("重复", "修订", 1)
    after = parse_topic(TOPIC, "# 口径\n## 乙\n重复")
    bundle = build_semantic_diff(
        build_assets({TOPIC: baseline[TOPIC].structured_doc}),
        build_assets({TOPIC: after}),
        file_hashes={TOPIC: after["content_sha256"]},
    )
    removed, moved = bundle.semantic_diffs[0]["topic_sections"]
    assert (
        removed["before_section"]["heading_path"][-1] == "甲" and removed["after_section"] is None
    )
    assert (
        moved["before_section"]["section_anchor"] == "p2"
        and moved["after_section"]["section_anchor"] == "p1"
    )


def test_ui_projection_cannot_mutate_approval_or_baseline(baseline):
    original = deepcopy(baseline)
    result = compile_patch(
        baseline,
        PROMOTE,
        allowed_file_paths={ONTOLOGY, MODEL},
        allowed_targets={PROFIT},
        allowed_new_refs=set(),
        authorized_targets=[PROFIT],
    )
    bundle = result.semantic_diff
    (item,) = bundle.semantic_diffs
    item["equivalence_checks"]["unit"]["status"] = "unverified"
    assert result.promotion_checks[PROFIT] == CHECKS
    fact = bundle.semantic_diff_facts["items"][0]
    assert fact["equivalence_checks"] == CHECKS
    assert fact["source_pending_sha256"] == fact["before_sha256"]
    assert fact["candidate_metric_sha256"] == fact["after_sha256"]
    result.validation.impact_summary["promotions"][PROFIT]["knowledge_refs"].clear()
    revised = compile_patch(baseline, dict(METRIC, required_filters=[])).semantic_diff
    change = next(
        d for d in revised.semantic_diffs[0]["field_diffs"] if d["field"] == "required_filters"
    )
    change["before"].clear()
    assert baseline == original


def test_segment_rule_and_removal_risk(baseline):
    created = compile_patch(baseline, RULE, SEGMENT)
    assert created.valid, created.issues
    for file in created.validation.prepared_files:
        baseline[file.file_path] = BaselineFileRecord(
            file.file_path, file.yaml_content, "next", file.structured_doc
        )
    modified = compile_patch(
        baseline,
        dict(RULE, effective_from="2026-01-01"),
        dict(SEGMENT, filter_predicate="issued > 1"),
    )
    assert modified.valid, modified.issues
    assert set(modified.semantic_diff.risk_flags) == {
        "segment_filter_changed",
        "effective_window_changed",
    }
    old = build_assets({TOPIC: parse_topic(TOPIC, TEXT)}, include_yaml=False)
    deleted = build_semantic_diff(old, {}, file_hashes={TOPIC: sha(TEXT)})
    assert deleted.risk_flags == ["asset_removed"] and deleted.risk_level == "L3"
    assert deleted.semantic_diffs[0]["topic_sections"][0]["after_section"] is None


def test_add_filter_and_detach_keep_old_dependencies(baseline):
    filters = ["day_num BETWEEN :start_day AND :end_day", "issued > 0"]
    added = compile_patch(baseline, dict(METRIC, required_filters=filters))
    assert added.valid, added.issues
    assert added.semantic_diff.risk_level == "L2"
    assert added.semantic_diff.semantic_diff_facts["items"][0]["added_required_filters"] == [
        "issued > 0"
    ]
    detached = compile_patch(
        baseline, dict(ATTACH, target_ref="pending_metric:air__profit", action="detach")
    )
    assert detached.valid, detached.issues
    assert detached.footprint.write_set == {PROFIT}
    assert {SALES, KNOWLEDGE["ref"], "field:air.sales.net_amount"} <= detached.footprint.read_set
    assert (
        prepared(detached, ONTOLOGY)["annotations"]["semantica"]["pending_metrics"][0][
            "knowledge_refs"
        ]
        == []
    )


def test_intent_round_trip_preserves_dialects_and_promotion_checks(baseline):
    # 1) Logical field with nonportable_dialects keeps dialects across JSON round-trip.
    model_doc = deepcopy(baseline[MODEL].structured_doc)
    field0 = model_doc["datasets"][0]["fields"][0]
    field0["expression"]["nonportable_dialects"] = [
        {"dialect": "presto", "expression": "other_col"}
    ]
    baseline[MODEL] = BaselineFileRecord(MODEL, render_canonical_yaml(model_doc), "base", model_doc)
    field_op = {
        "op": "ensure_logical_field",
        "file_path": MODEL,
        "dataset_name": model_doc["datasets"][0]["name"],
        "field_name": field0["name"],
        "column": field0["expression"]["sql"].strip(),
        "description": "补充说明",
    }
    intent1 = PatchIntent(operations=[field_op])
    roundtrip1 = PatchIntent.model_validate_json(intent1.model_dump_json())
    res1 = SemanticPatchCompiler().compile(baseline, intent1)
    res1_rt = SemanticPatchCompiler().compile(baseline, roundtrip1)
    assert res1.valid and res1_rt.valid
    assert res1.validation.prepared_files == res1_rt.validation.prepared_files
    assert res1.semantic_diff.risk_level == res1_rt.semantic_diff.risk_level
    assert res1.semantic_diff.facts_sha256 == res1_rt.semantic_diff.facts_sha256
    assert prepared(res1_rt, MODEL)["datasets"][0]["fields"][0]["expression"][
        "nonportable_dialects"
    ] == [{"dialect": "presto", "expression": "other_col"}]

    # 2) PromotePendingMetric + description-only DefineDerivedMetric keeps promotion_checks & L2.
    desc_op = {
        "op": "define_derived_metric",
        "file_path": MODEL,
        "ref": PROFIT,
        "mode": "update",
        "description": "补充说明",
    }
    intent2 = PatchIntent(operations=[PROMOTE, desc_op])
    roundtrip2 = PatchIntent.model_validate_json(intent2.model_dump_json())
    res2 = SemanticPatchCompiler().compile(baseline, intent2)
    res2_rt = SemanticPatchCompiler().compile(baseline, roundtrip2)
    assert res2.valid and res2_rt.valid
    assert res2.validation.prepared_files == res2_rt.validation.prepared_files
    assert res2.promotion_checks == res2_rt.promotion_checks == {PROFIT: CHECKS}
    assert res2.semantic_diff.risk_level == res2_rt.semantic_diff.risk_level == "L2"
    assert res2.semantic_diff.facts_sha256 == res2_rt.semantic_diff.facts_sha256

    # 3) All 16 operation variants (including DeclareRelationship.partition_alignment) round-trip.
    all_ops = [
        ADD,
        REVISE,
        RULE,
        SCENARIO,
        PENDING,
        DATASET,
        FIELD,
        METRIC,
        DERIVED,
        JOIN,
        BIND,
        SEGMENT,
        REMAP,
        REPLACE,
        ATTACH,
        PROMOTE,
    ]
    for raw_op in all_ops:
        intent = PatchIntent(operations=[raw_op])
        reloaded = PatchIntent.model_validate_json(intent.model_dump_json())
        assert reloaded == intent
    join_intent = PatchIntent(operations=[JOIN])
    assert '"from"' in join_intent.model_dump_json()
    assert '"left"' not in join_intent.model_dump_json()


def test_corrupt_related_ontology_null_annotations_and_metric_identity_return_issues(baseline):
    # 1) Related ontology has ontology=None during BindConcept -> structured valid=False.
    broken_ont = deepcopy(baseline)
    bad_doc = dict(broken_ont[ONTOLOGY].structured_doc, ontology=None)
    broken_ont[ONTOLOGY] = BaselineFileRecord(ONTOLOGY, "name: air\n", "base", bad_doc)
    res_bind = compile_patch(broken_ont, BIND)
    assert not res_bind.valid
    assert any(issue.file_path == ONTOLOGY for issue in res_bind.issues)

    # 2) Target ontology has annotations=None -> structured valid=False, zero AttributeError.
    null_ann = deepcopy(baseline)
    ann_doc = dict(null_ann[ONTOLOGY].structured_doc, annotations=None)
    null_ann[ONTOLOGY] = BaselineFileRecord(
        ONTOLOGY, render_canonical_yaml(ann_doc), "base", ann_doc
    )
    new_pending = {
        "op": "declare_pending_metric",
        "file_path": ONTOLOGY,
        "ref": "metric:air__extra",
        "display_name": "附加指标",
        "business_formula": "收入加权",
        "pending_reason": "待补表",
    }
    res_ann = compile_patch(null_ann, new_pending)
    assert not res_ann.valid
    assert any(
        issue.file_path == ONTOLOGY
        and issue.path == "annotations"
        and issue.code == "SEMANTIC_SCHEMA_VIOLATION"
        for issue in res_ann.issues
    )
    res_promote_null = compile_patch(
        null_ann, PROMOTE, allowed_targets={PROFIT}, allowed_new_refs=set()
    )
    assert not res_promote_null.valid
    assert any(
        issue.file_path == ONTOLOGY and issue.code == "SEMANTIC_SCHEMA_VIOLATION"
        for issue in res_promote_null.issues
    )

    # 3) Corrupt metric extension ref=None -> structured valid=False pointing at MODEL.
    broken_metric = deepcopy(baseline)
    bad_model = deepcopy(broken_metric[MODEL].structured_doc)
    bad_model["datasets"][0]["metrics"][0]["nonportable_extensions"][0]["data"]["ref"] = None
    broken_metric[MODEL] = BaselineFileRecord(MODEL, "name: air\n", "base", bad_model)
    res_metric = compile_patch(
        broken_metric,
        {
            "op": "revise_metric",
            "file_path": MODEL,
            "dataset_name": "sales",
            "ref": SALES,
            "description": "改描述",
        },
        allowed_targets={SALES},
    )
    assert not res_metric.valid
    assert any(
        issue.file_path == MODEL and issue.code == "SEMANTIC_SCHEMA_VIOLATION"
        for issue in res_metric.issues
    )


def test_l0_requires_non_empty_base_commit():
    for missing_commit in (None, ""):
        baseline = {}
        advance(baseline, dict(ADD, create_file=True, ontology_name="air"))
        rec = baseline[ONTOLOGY]
        baseline[ONTOLOGY] = BaselineFileRecord(
            rec.file_path, rec.yaml_content, missing_commit, rec.structured_doc
        )
        result = compile_patch(
            baseline, dict(REVISE, ref=ADD["ref"], description=" " + ADD["description"])
        )
        assert result.valid
        assert result.semantic_diff.risk_level == "L1"


def test_evidence_only_rejects_inconsistent_topic_identity_and_markdown(baseline):
    # Tamper structured_doc.ref while keeping path knowledge/air/sales.md -> must be rejected.
    tampered = deepcopy(baseline)
    bad_topic = dict(tampered[TOPIC].structured_doc, ref="knowledge:air__fake")
    tampered[TOPIC] = BaselineFileRecord(TOPIC, tampered[TOPIC].yaml_content, "base", bad_topic)
    with pytest.raises(AppError) as err:
        SemanticPatchCompiler.compile_evidence_only(
            tampered,
            [
                {
                    "evidence_id": "ev_fake",
                    "ref": "knowledge:air__fake",
                    "file_path": TOPIC,
                }
            ],
            allowed_targets={"knowledge:air__fake"},
            allowed_file_paths={TOPIC},
        )
    assert err.value.code == "SEMANTIC_SCHEMA_VIOLATION"

    # Tamper raw markdown so it diverges from structured_doc -> must also be rejected.
    diverged = deepcopy(baseline)
    diverged[TOPIC] = BaselineFileRecord(
        TOPIC, "# 标题\n\n另一段正文", "base", diverged[TOPIC].structured_doc
    )
    with pytest.raises(AppError) as err2:
        SemanticPatchCompiler.compile_evidence_only(
            diverged,
            [
                {
                    "evidence_id": "ev_div",
                    "ref": KNOWLEDGE["ref"],
                    "file_path": TOPIC,
                }
            ],
        )
    assert err2.value.code == "SEMANTIC_SCHEMA_VIOLATION"

    # Null scalar in YAML baseline (description: null) must be rejected via preflight().
    null_desc = deepcopy(baseline)
    bad_ont = dict(null_desc[ONTOLOGY].structured_doc, description=None)
    null_desc[ONTOLOGY] = BaselineFileRecord(
        ONTOLOGY, render_canonical_yaml(bad_ont), "base", bad_ont
    )
    with pytest.raises(AppError) as err3:
        SemanticPatchCompiler.compile_evidence_only(
            null_desc,
            [{"evidence_id": "ev_null", "ref": CODE, "file_path": ONTOLOGY}],
        )
    assert err3.value.code == "SEMANTIC_SCHEMA_VIOLATION"


def test_topic_insert_and_rewrite_under_same_heading_does_not_fabricate_modified_pair():
    before = parse_topic(TOPIC, "# 口径\n\n原文")
    after = parse_topic(TOPIC, "# 口径\n\n插入\n\n改写")
    bundle = build_semantic_diff(
        build_assets({TOPIC: before}),
        build_assets({TOPIC: after}),
        file_hashes={TOPIC: after["content_sha256"]},
    )
    changes = [s["change"] for s in bundle.semantic_diffs[0]["topic_sections"]]
    assert changes == ["removed", "added", "added"]
