"""Public projections of verified claims against an immutable B1 catalog."""

import json

import pytest
from test_sql_variant_integration import CRV_DOCUMENT, claim, pinned
from test_verified_variant_evidence import verified

from semantica_agent.modules.distillation.evidence_identity import semantic_fingerprint
from semantica_agent.modules.distillation.filter_facts import verify_delivered_facts
from semantica_agent.modules.distillation.native_plan import NativePlan, PlanBlocker
from semantica_agent.modules.distillation.sql_variant_admission import PinnedZoneBCatalog
from semantica_agent.modules.distillation.topic_evidence import SourceSpan
from semantica_agent.modules.semantics.native import validate_tree

TABLE = "catalog.ns.raw_source"
PAIR = ("a", "v1")
COLUMNS = ("col_a", "col_b", "col_c", "col_d")


def snapshot(comments, table=TABLE, **changes):
    return (
        dict(
            table_fqn=table,
            project_id="demo",
            batch_id="pin",
            columns_json=json.dumps(
                [
                    dict(
                        column_name=name,
                        data_type="string",
                        partition_status="non_partition",
                        **comments.get(name, {}),
                    )
                    for name in COLUMNS
                ]
            ),
            partition_columns_json="[]",
            grain_candidates_json='["col_d"]',
        )
        | changes
    )


def build(
    first=None,
    *,
    second=None,
    declarations=(),
    group=None,
    conditioned=True,
    unclaimed=(),
    predicate="col_a = '<time>'",
    extra=(),
    source=TABLE,
    executable=False,
    excluded=(),
    restricted=(),
    project="demo",
):
    comments = {"col_a": first or {}, "col_b": second or {}}
    catalog = PinnedZoneBCatalog.from_tables(
        [snapshot(comments, project_id=project), *extra], b_snapshot_ref="pin", project_id=project
    )
    claims, lines = [], []

    def add(kind, text, obj="对象"):
        lines.append(text)
        claims.append(
            verified(
                kind,
                text,
                len(lines),
                target="汇总",
                object=obj,
                unit="不适用",
                **({"conditions": ["适用范围内"]} if conditioned and obj == group else {}),
            )
        )

    add("formula", "SUM(col_c)")
    add("definition", f"table: {source}")
    if executable:
        add("definition", "grain: col_d")
    lines.extend(["## WHERE 过滤条件", "| 条件 | 说明 |", "|---|---|"])
    add("filter", f"| {predicate} | 值仅示例 |")
    if second is not None:
        add("filter", "| col_b = '<time>' | 值仅示例 |")
    lines.append("## 说明")
    for declaration in declarations:
        add("definition", declaration)
    if group:
        lines.append("## 维度可拆解性")
        add("definition", f"| {group} | ✅ | GROUP BY | — |", group)
    lines.extend(unclaimed)
    plan = NativePlan(
        {},
        claims,
        True,
        zone_b_catalog=catalog,
        document_texts={PAIR: "\n".join(lines)},
        excluded_spans={"汇总": {(*PAIR, i, i) for i in excluded}},
        restricted_identifiers=restricted,
        document_lines={
            PAIR: {
                i: SourceSpan(doc_id="a", version_id="v1", start_line=i, end_line=i)
                for i in range(1, len(lines) + 1)
            }
        },
    )
    before = [
        (semantic_fingerprint(c.statement), c.sources[0].fingerprint, list(c.spans()))
        for c in claims
    ]
    plan.build()
    assert before == [
        (semantic_fingerprint(c.statement), c.sources[0].fingerprint, list(c.spans()))
        for c in claims
    ]
    return plan


def pending(plan, labels):
    assert not plan.review_blockers, plan.review_blockers
    metric = plan.claims[0]
    assert metric.destination == "pending_metrics" and not plan.physical
    assert {p.split("/")[0] for p in plan.docs} == {"ontology", "knowledge"}
    assert not list(validate_tree(plan.docs, "warehouse"))
    assert not any(name in str(plan.docs).casefold() for name in (*COLUMNS, "raw_source"))
    assert [f.public_field for f in metric.delivered_facts] == labels
    assert all(f.kind == "example" and not f.executable for f in metric.delivered_facts)
    topics = [d for p, d in plan.docs.items() if p.startswith("knowledge/")]
    assert all(label in topics[0]["markdown"] for label in labels)
    assert (
        verify_delivered_facts(
            plan.assets[metric.ref], topics, metric.delivered_facts, topic_bindings=plan.bindings
        )["ok"]
        is True
    )


@pytest.mark.parametrize("key", ["column_business_comment", "column_comment", "comment"])
def test_pinned_label(key):
    plan = build({key: "甲类别"})
    pending(plan, ["甲类别"])
    assert "甲类别" not in plan.zone_b_catalog.model_dump_json()


@pytest.mark.parametrize("conditioned", [True, False])
def test_positive_grouping(conditioned):
    plan = build({"column_comment": "甲类别"}, group="col_a", conditioned=conditioned)
    pending(plan, ["甲类别"])
    rule = plan.assets[plan.claims[-1].ref].payload
    assert rule["description"] == "可按甲类别分组。"
    assert "甲类别" in rule["scope"]
    assert plan.assets[rule["concept_refs"][0]].payload["description"] == rule["description"]


def unproven(plan):
    assert plan.claims[0].blocker_code == "FILTER_FIELD_UNPROVEN", plan.review_blockers
    assert not plan.docs and not plan.physical


@pytest.mark.parametrize(
    "role",
    [
        "依赖字段",
        "来源字段",
        "关联字段",
        "涉及字段",
        "引用字段",
        "筛选字段",
        "过滤字段",
        "条件字段",
        "分组字段",
        "输出字段",
        "字段",
        "依赖列",
        "字段依赖",
        "列来源",
        "分区列",
        "source column",
        "field dependency",
        "column filter",
        "grouping field",
    ],
)
def test_role_is_only_metadata(role):
    declaration = (f"- {role}: `col_a`",)
    pending(build({"comment": "甲类别"}, declarations=declaration), ["甲类别"])
    unproven(build(declarations=declaration))


def test_priority():
    comments = dict(column_business_comment="甲类别", column_comment="乙类别", comment="丙类别")
    pending(build(comments), ["甲类别"])
    pending(build(comments, declarations=("- 依赖字段: `col_a`", "甲分级: `col_a`")), ["甲分级"])
    unproven(build(comments, declarations=("甲分级: `col_a`", "乙分级: `col_a`")))


@pytest.mark.parametrize(
    "value",
    [
        "",
        "  ",
        "col_a",
        "ＣＯＬ＿Ａ",
        "cоl_a",
        "col_b",
        "raw_source",
        "其他col_c",
        "another_name",
        "unknown",
        "该字段",
        "依赖字段",
        "x + 5",
        "SUM(x)",
        "GROUP BY",
        "SELECT x",
        "x=y",
        "a/b",
        "a.b.c",
        "ｃａｔａｌｏｇ",
        "字段：甲",
        "字段分组",
        "column reference",
        "іԁ",
        "cоlumո",
        "сatЖ Category",
        "ѕеlесt x",
        "FROM x",
        "WHERE x",
        "CASE WHEN",
        "PARTITION BY x",
        "x >= 0",
    ],
)
def test_unsafe_comment(value):
    unproven(build({"column_comment": value}))


def test_excluded_declaration_and_restricted_comment():
    unproven(build(declarations=("甲类别: `col_a`",), excluded=(8,)))
    unproven(build({"comment": "甲类别"}, restricted={"甲类别"}))
    pending(
        build({"comment": "乙类别"}, declarations=("甲类别: `col_a`",), excluded=(8,)), ["乙类别"]
    )


@pytest.mark.parametrize("project", [None, "another"])
def test_label_requires_exact_owner_project(project):
    unproven(build({"comment": "甲类别"}, project=project))


def test_rebuild_rechecks_changed_pin():
    plan = build({"comment": "甲类别"})
    pending(plan, ["甲类别"])
    proof = plan.zone_b_catalog.tables[0].model_copy(update={"snapshot_ref": "other"})
    plan.zone_b_catalog = PinnedZoneBCatalog.from_tables(
        [proof], project_id="demo", b_snapshot_ref="other"
    )
    plan.build()
    unproven(plan)


def test_no_partial_coverage_or_collisions():
    first = {"column_comment": "甲类别"}
    unproven(build(first, second={}))
    unproven(build(first, second=first))
    pending(build(first, second={"comment": "乙类别"}), ["甲类别", "乙类别"])


def test_ambiguous_catalog():
    other = snapshot({"col_a": {"comment": "乙类别"}}, "other.ns.raw_source")
    plan = build({"comment": "甲类别"}, source="ns.raw_source", extra=[other])
    # Physical proof rejects the ambiguous table before pending projection runs.
    assert plan.claims[0].blocker_code == "TABLE_AMBIGUOUS" and not plan.docs


def test_conflicting_multi_source_column_cannot_use_either_comment():
    other = "catalog.ns.second_source"
    catalog = PinnedZoneBCatalog.from_tables(
        [
            snapshot({"col_a": {"comment": label}}, table)
            for table, label in [(TABLE, "甲类别"), (other, "乙类别")]
        ],
        b_snapshot_ref="pin",
        project_id="demo",
    )
    metric = claim(text="SUM(col_c)", target="汇总")
    document = (
        f"## 涉及表\n- {TABLE}\n- {other}\n## WHERE 过滤条件\n"
        "| 条件 | 说明 |\n|---|---|\n| col_a = '<time>' | 值仅示例 |"
    )
    plan = NativePlan({}, [metric], True, zone_b_catalog=catalog, document_texts={PAIR: document})
    plan.build()
    unproven(plan)


def test_executable_public_prose_uses_authorized_label():
    plan = build({"column_comment": "甲类别"}, executable=True)
    assert plan.claims[0].destination == "metric"
    topic = next(doc for path, doc in plan.docs.items() if path.startswith("knowledge/"))
    assert "甲类别" in topic["markdown"] and "col_a" not in topic["markdown"]
    assert not list(validate_tree(plan.docs, "warehouse"))


@pytest.mark.parametrize("conditioned", [True, False])
def test_unlabelled_grouping_blocks(conditioned):
    plan = build({"comment": "甲类别"}, group="col_b", conditioned=conditioned)
    assert not plan.docs
    assert plan.claims[-1].blocker_code == "BUSINESS_RULE_UNSUPPORTED"


def test_grouping_label_must_be_distinct_and_verified():
    plan = build({"comment": "甲类别"}, group="col_b", declarations=("甲类别: `col_b`",))
    assert not plan.docs and plan.claims[-1].blocker_code == "BUSINESS_RULE_UNSUPPORTED"
    plan = build({"comment": "甲类别"}, group="col_a", declarations=("甲分级: `col_a`",))
    pending(plan, ["甲分级"])
    assert plan.assets[plan.claims[-1].ref].payload["description"] == "可按甲分级分组。"


@pytest.mark.parametrize("change", [dict(batch_id="old"), dict(project_id="other")])
def test_foreign_label_cannot_fill_gap(change):
    other = snapshot({"col_a": {"comment": "乙类别"}}, **change)
    unproven(build(extra=[other]))


@pytest.mark.parametrize("name", ["col_c", "col_b", "raw_source", "ＣＯＬ＿Ｂ"])
def test_no_rewriting_unrelated_assertions(name):
    plan = build({"comment": "甲类别"}, declarations=(f"仅限 {name} 的说明",))
    assert not plan.docs and plan.claims[-1].blocker_code == "BUSINESS_RULE_UNSUPPORTED"


@pytest.mark.parametrize("layer", ["ontology", "knowledge", "semantic_models", "scope"])
@pytest.mark.parametrize("disclosure", ["col_b", "_col_b_", "col&#95;b", "col**_**b"])
def test_final_guard_rejects_late_disclosure(monkeypatch, layer, disclosure):
    changes = NativePlan._changes

    def inject(plan):
        if layer == "semantic_models":
            model = next(doc for path, doc in plan.docs.items() if path.startswith(layer))
            model["description"] = f"包含 {disclosure}"
        elif layer == "knowledge":
            topic = next(doc for path, doc in plan.docs.items() if path.startswith(layer))
            topic["markdown"] = topic["markdown"].replace("甲类别", disclosure)
        elif layer == "scope":
            rule = next(
                rule
                for path, doc in plan.docs.items()
                if path.startswith("ontology/")
                for rule in doc.get("annotations", {}).get("semantica", {}).get("rules", [])
            )
            rule["scope"] = disclosure
        else:
            ontology = next(doc for path, doc in plan.docs.items() if path.startswith(layer))
            ontology["ontology"][0]["description"] = f"包含 {disclosure}"
        return changes(plan)

    monkeypatch.setattr(NativePlan, "_changes", inject)
    with pytest.raises(PlanBlocker) as blocked:
        build({"comment": "甲类别"}, group="col_a", executable=layer == "semantic_models")
    assert blocked.value.code == "PUBLIC_TEXT_UNSAFE"


@pytest.mark.parametrize(
    "changes",
    [{"project_id": None}, {"batch_id": None}, {"snapshot_ref": "pin", "batch_id": "old"}],
)
def test_schema_only_rows_do_not_authorize_comments(changes):
    row = snapshot({"col_a": {"comment": "甲类别"}}, **changes)
    catalog = PinnedZoneBCatalog.from_tables([row], project_id="demo", b_snapshot_ref="pin")
    (proof,) = catalog.tables
    assert "col_a" in proof.columns and proof.column_label("col_a") is None


def test_unclaimed_rows_cannot_override_pin_or_prove_grouping():
    rows = [
        "## 涉及字段", "| 字段 | 业务名称 |", "|---|---|",
        "| col_a | 伪造说明 |", "| col_b | 未核验 |",
    ]
    pending(build({"comment": "甲类别"}, unclaimed=rows), ["甲类别"])
    unproven(build({"comment": "甲类别"}, unclaimed=rows, restricted={"甲类别"}))
    plan = build({"comment": "甲类别"}, unclaimed=rows, group="col_b")
    assert not plan.docs and plan.claims[-1].blocker_code == "BUSINESS_RULE_UNSUPPORTED"
    # When pinned comments exist, an uncommented filter cannot fall back to unverified Markdown.
    unproven(build({"comment": "甲类别"}, second={"comment": ""}, unclaimed=rows))


@pytest.mark.parametrize(
    "label",
    [
        "Order Date",
        "Order Status",
        "End Date",
        "Group Size",
        "Like Count",
        "Time Between Events",
        "Join Date",
        "订单金额（元）",
    ],
)
def test_descriptive_label_preserves_table_proof(label):
    lines = ["SUM(col_c)", f"| {TABLE} | `col_c` | {label} |", "grain: col_d"]
    claims = [
        verified("formula" if i == 1 else "definition", line, i, target="汇总")
        for i, line in enumerate(lines, 1)
    ]
    catalog = PinnedZoneBCatalog.from_tables(
        [snapshot({})], project_id="demo", b_snapshot_ref="pin"
    )
    plan = NativePlan(
        {}, claims, True, zone_b_catalog=catalog, document_texts={PAIR: "\n".join(lines)}
    )
    plan.build()
    assert claims[0].destination == "metric", plan.review_blockers
    pending(build({"comment": label}), [label])


@pytest.mark.parametrize("field", ["examples", "instructions"])
@pytest.mark.parametrize("text", ["col_b", "_col_b_", "col&#95;b", "col**_**b", "`col\u200b_b`"])
def test_late_ai_context_disclosure(monkeypatch, field, text):
    changes = NativePlan._changes

    def inject(plan):
        model = next(d for p, d in plan.docs.items() if p.startswith("semantic_models/"))
        metric = model["datasets"][0]["metrics"][0]
        metric["ai_context"] = {field: [text] if field == "examples" else text}
        assert not list(validate_tree(plan.docs, "warehouse"))
        return changes(plan)

    monkeypatch.setattr(NativePlan, "_changes", inject)
    with pytest.raises(PlanBlocker) as blocked:
        build({"comment": "甲类别"}, executable=True)
    assert blocked.value.code == "PUBLIC_TEXT_UNSAFE"


@pytest.mark.parametrize("text", ["_col_b_", "col&#95;b", "col**_**b"])
def test_formatted_identifier_in_business_prose_blocks(text):
    plan = build({"comment": "甲类别"}, declarations=(f"仅限 {text} 的说明",))
    assert not plan.docs and plan.review_blockers


def test_input_restriction_wins_over_identity_alias():
    parent = claim(text="SUM(Amount)")
    document = CRV_DOCUMENT + "## 公式\nSUM(Amount)\n"
    lines = {
        i: SourceSpan(doc_id="a", version_id="v1", start_line=i, end_line=i)
        for i, _ in enumerate(document.splitlines(), 1)
    }
    plan = NativePlan(
        {},
        [parent],
        True,
        zone_b_catalog=pinned(),
        document_texts={PAIR: document},
        document_lines={PAIR: lines},
        restricted_identifiers={"Category"},
        evidence_identifiers={"category"},
    )
    assert plan.build(), plan.review_blockers
    topic = next(d for p, d in plan.docs.items() if p.startswith("knowledge/"))
    assert "category" not in topic["markdown"].casefold()
    assert "该字段等于「A」" in topic["markdown"]


def test_executable_alias_only_at_bound_field():
    plan = build(executable=True, predicate="col_c = '<time>'")
    assert plan.claims[0].destination == "metric"
    topic = next(d for p, d in plan.docs.items() if p.startswith("knowledge/"))
    assert "col_c等于示例值" in topic["markdown"]
    with pytest.raises(PlanBlocker) as blocked:
        build(executable=True, predicate="col_c = 'col_c'")
    assert blocked.value.code == "PUBLIC_TEXT_UNSAFE"
