"""Wave 21-G settlement through frozen evidence and native assets."""

import json

import pytest
from sqlalchemy import select
from test_sql_variant_admission import SNAPSHOT, _batch, _committed, _config, _table
from test_sql_variant_integration import _new_run, _publish_release, add_document
from test_sql_variant_integration import sources as sources
from test_sql_variant_integration import warehouse as warehouse
from test_wave6e_settlement import item, narrative
from test_wave19g_native_projection import HEADER, PAIR, ROOT, ROW, SQL, build, claim
from test_wave20e_draft_and_composite import statement
from test_wave20g_native_projection import standalone

from semantica_agent.core.errors import AppError
from semantica_agent.modules.distillation import evidence_ledger as ledger
from semantica_agent.modules.distillation import synthesis_draft as draft
from semantica_agent.modules.distillation.evidence_identity import semantic_fingerprint
from semantica_agent.modules.distillation.native_plan import NativePlan, PlanBlocker
from semantica_agent.modules.distillation.sql_variant_admission import PinnedZoneBCatalog
from semantica_agent.modules.semantics.native import validate_tree


@pytest.mark.parametrize(
    "text",
    [
        "- fingerprint: `fp_abc123`",
        "- variant_id: `001`",
        "提取日期：2025年1月1日",
        "提取时间：2024-02-29T23:59:59Z",
        "extraction_count: 42",
    ],
)
def test_provenance_requires_substantive_sibling(text):
    plan = build(extra=text)
    assert plan.claims[-1].destination == "skip" and not plan.claims[-1].ref
    assert list(plan.claims[-1].spans()) and plan.docs == build().docs
    assert not standalone(claim("definition", text, 1)).docs


@pytest.mark.parametrize(
    "options",
    [
        dict(extra="提取日期：2025-13-99"),
        dict(extra="提取时间：2024-02-29T25:00:00Z"),
        dict(extra="提取日期：2025年2月29日"),
        dict(extra="fingerprint: fp_abc；仅限甲"),
        dict(extra="variant_id: 001", annotations=["仅甲"]),
        dict(extra="variant_id: 001", raw="variant_id: 002"),
        dict(extra="variant_id: 001", raw="variant_id: 001 WHERE col_a=1"),
    ],
)
def test_mixed_or_unverified_identity_blocks(options):
    plan = build(**options)
    assert not plan.docs and plan.claims[-1].blocker_code == "BUSINESS_RULE_UNSUPPORTED"


def test_technical_boundary_cannot_authorize_skip():
    boundary = claim("boundary", "variant_id: 001", 1)
    definition = claim("definition", "fingerprint: fp_abc123", 2)
    plan = standalone(boundary, definition)
    assert not plan.docs and definition.destination != "skip"


@pytest.mark.parametrize("kind", ["boundary", "process", "scenario"])
def test_provenance_in_public_prose_blocks(kind):
    text = "解读说明：介绍 fingerprint: fp_abc123。"
    peer = claim(kind, text, 2) if kind == "boundary" else narrative(kind, text, line=2)
    plan = standalone(claim("definition", "甲项属性", 1), peer)
    assert peer.destination == "review_blocker" and "fp_abc123" not in str(plan.docs)


def test_exclusion_is_not_background():
    plan = build(grain=True, extra="使用说明：用于保留甲项，剔除乙项。",
                 kind="boundary", scope="变体分类")
    assert plan.claims[0].destination != "metric"
    assert plan.claims[-1].destination != "topic"


def test_multiline_inheritance_remains_pending_once():
    condition = "继承外层 WHERE 的时间范围条件"
    plan = build(grain=True, kind="filter", scope="变体分类",
                 extra=f"## 时间语义\n- 依赖字段: `col_a`\n- 时间过滤：{condition}\n{condition}")
    assert plan.claims[0].destination == "pending_metrics"
    assert sum(d.get("markdown", "").count(condition) for d in plan.docs.values()) == 1


@pytest.mark.parametrize("separator", ["；", ""])
def test_flat_time_declaration_needs_anchored_heading_and_column(separator):
    text = f"时间语义{separator}依赖字段: `col_a`"
    raw = "### 时间语义\n- 依赖字段: `col_a`"
    plan = build(extra=text, raw=raw, scope=ROOT + " > 时间语义")
    assert plan.docs and plan.claims[0].ref == plan.claims[-1].ref
    assert not build(extra=text, raw=raw.replace("col_a", "col_b")).docs
    assert not build(extra=text, raw=raw, dropped=[4]).docs


def test_inferred_row_recovers_header_but_never_binds_dimension():
    raw = f"## 维度说明\n{HEADER}\n|---|---|---|---|\n{ROW}"
    plan = build(extra=ROW, raw=raw, scope="变体分类 / 维度说明")
    assert plan.docs and plan.claims[-1].ref == plan.claims[0].ref
    assert "dim_x" not in str(plan.docs) and not plan.claims[-1].mapping_refs
    assert not build(extra=ROW, raw=raw.replace("限制", "条件")).docs
    assert not build(extra=ROW, raw=raw, scope="其他 / 维度说明").docs


def test_collective_dictionary_never_supplies_member_labels():
    row = "| 甲类 | `col_a`、`col_b` | 记录来源、去向 |"
    doc = "| 分类 | 代表字段 | 说明 |\n|---|---|---|\n" + row
    for source, ok in [
        (doc, True),
        (doc.replace("分类", "字段"), False),
        (doc.replace("来源、去向", "col_a"), False),
        (doc.replace("来源、去向", "来源/去向"), False),
        (doc.replace("记录来源、去向", "分子项/分母项"), False),
        (f"# {ROOT}\n## 字段说明\n" + doc, True),
        ("# 其他指标\n## 筛选值分布\n" + doc, False),
        ("# 其他指标\n" + doc, False),
        (f"# {ROOT}\n## 筛选值分布\n" + doc, False),
        (f"# {ROOT}\n# {ROOT}\n" + doc, False),
    ]:
        peer = claim("definition", source.splitlines()[-1], len(source.splitlines()))
        plan = NativePlan({}, [peer], True, document_texts={PAIR: source})
        plan.build()
        assert bool(plan.docs) == ok
        if ok:
            assert peer.destination == "rule" and not peer.mapping_refs
            assert "甲类" in str(plan.docs) and "记录来源、去向" in str(plan.docs)
            assert "col_a" not in str(plan.docs) and "col_b" not in str(plan.docs)


@pytest.mark.parametrize(
    "note",
    [
        "ELSE 0",
        "谓词为未知或为假时，返回 0",
        "谓词为假或未知时，该行贡献为 0（ELSE 0）",
        "WHEN 谓词为假或未知时，返回 0",
    ],
)
def test_fallback_complete(note):
    plan = build(sql=SQL, exceptions=[note], grain=True)
    assert plan.physical and plan.claims[0].statement.exceptions == [note]


@pytest.mark.parametrize(
    "note",
    [
        "谓词为假时，返回 0",
        "谓词为假或未知时，返回 1（ELSE 0）",
        "其他谓词为假或未知时，返回 0",
        "ELSE 1",
    ],
)
def test_fallback_rejects_partial_or_foreign(note):
    assert not build(sql=SQL, exceptions=[note], grain=True).docs


@pytest.mark.parametrize("grain", [True, False])
def test_inherited_time_without_contract_stays_pending_once(grain):
    condition = "继承外层 WHERE 的时间范围条件"
    plan = build(
        extra="时间过滤：" + condition,
        kind="filter",
        scope="变体分类",
        annotations=[condition],
        grain=grain,
    )
    assert plan.claims[0].destination == "pending_metrics"
    markdown = "".join(d.get("markdown", "") for d in plan.docs.values())
    assert markdown.count(condition) == 1


@pytest.mark.parametrize(
    "partition,grain,complete,expected,dependency,cond",
    [
        (False, True, True, "metric", "甲项", "继承外层 WHERE 的时间范围条件"),
        (False, True, True, "pending_metrics", "乙项", "继承外层 WHERE 的时间范围条件"),
        (False, True, True, "pending_metrics", "甲项", "继承甲段指定的区间"),
        (True, True, True, "pending_metrics", "甲项", "继承外层 WHERE 的时间范围条件"),
        (False, False, True, "pending_metrics", "甲项", "继承外层 WHERE 的时间范围条件"),
        (False, True, False, "pending_metrics", "甲项", "继承外层 WHERE 的时间范围条件"),
    ],
)
def test_inherited_range_needs_temporal_proof_and_grain(
    partition, grain, complete, expected, dependency, cond
):
    lines, claims = [], []

    def add(kind, text, **options):
        claims.append(claim(kind, text, len(lines) + 1, **options))
        lines.extend(text.splitlines())

    lines.append("# " + ROOT)
    add("formula", "SUM(col_b)")
    add("definition", "table: db.tbl_a")
    if grain:
        add("definition", "grain: col_g", grain="col_g")
    lines.extend(["## WHERE 过滤条件", "| 条件 | 说明 |", "|---|---|"])
    add("filter", "| col_a >= '2025-01-01' | 必须执行 |")
    if complete:
        add("filter", "| col_a < '2025-02-01' | 必须执行 |")
    add("definition", "## 时间语义\n- 依赖字段: `col_a`", object=dependency)
    add("filter", "时间过滤：" + cond, conditions=[cond])
    catalog = PinnedZoneBCatalog.from_tables(
        [
            dict(
                table_fqn="cat.db.tbl_a",
                project_id="demo",
                batch_id="pin",
                columns=[
                    dict(column_name="col_a", data_type="date", column_comment="业务日期"),
                    "col_b",
                    "col_g",
                ],
                grain_candidates=["col_g"],
                partition_columns=["col_a"] if partition else [],
            )
        ],
        b_snapshot_ref="pin",
        project_id="demo",
    )
    plan = NativePlan(
        {}, claims, True, zone_b_catalog=catalog, document_texts={PAIR: "\n".join(lines)}
    )
    plan.build()
    assert claims[0].destination == expected, (plan.review_blockers, claims[0].reason)
    if expected == "metric":
        assert len(plan.assets[claims[0].ref].payload["required_filters"]) == 2


@pytest.mark.parametrize("annotation", ["值仅示例", "（值仅示例）", "(值仅示例)"])
def test_example_annotation_already_belongs_to_filter_fact(annotation):
    def add(claims, lines):
        row = "| col_a = '<time>' | 时间筛选(值仅示例) |"
        lines.extend(["## WHERE 过滤条件", "| 条件 | 说明 |", "|---|---|", row])
        claims.append(claim("filter", row, len(lines), conditions=[annotation]))

    plan = build(grain=True, alter=add)
    assert plan.claims[0].destination == "metric"
    assert [f.kind for f in plan.claims[0].delivered_facts] == ["example"]


def mapped(*types, before=None):
    claims, tables = [], []
    for index, kind in enumerate(types, 1):
        table = f"cat.db.tbl_{index}"
        tables.append(
            dict(
                table_fqn=table,
                project_id="demo",
                batch_id="pin",
                columns=[dict(column_name="col_a", data_type=kind)],
                grain_candidates=["col_a"],
            )
        )
        peer = claim("definition", "甲项属性", index)
        peer.mapping_evidence = [
            dict(proposed_table_ref=table, proposed_column="col_a", b_column_verified=True)
        ]
        claims.append(peer)
    catalog = PinnedZoneBCatalog.from_tables(tables, b_snapshot_ref="pin", project_id="demo")
    plan = NativePlan(
        before or {},
        claims,
        True,
        zone_b_catalog=catalog,
        document_texts={PAIR: "\n".join(c.statement.assertion for c in claims)},
    )
    plan.build()
    return plan


@pytest.mark.parametrize(
    "physical,base",
    [
        ("timestamp(3)", "Timestamp"),
        ("date", "Date"),
        ("decimal(12,2)", "Decimal"),
        ("bigint", "Integer"),
        ("double", "Decimal"),
        ("boolean", "Boolean"),
    ],
)
def test_bound_concept_uses_pinned_type(physical, base):
    plan = mapped(physical)
    assert plan.claims[0].mapping_refs and not list(validate_tree(plan.docs, "warehouse"))
    (concept,) = [c for d in plan.docs.values() for c in d.get("ontology", [])]
    assert concept["extends"] == [base]


def test_consistent_types_allow_multiple_mappings():
    plan = mapped("timestamp", "timestamp(3)")
    assert all(c.mapping_refs for c in plan.claims)
    assert [c["extends"] for d in plan.docs.values() for c in d.get("ontology", [])] == [
        ["Timestamp"]
    ]


def test_reviewed_type_is_immutable_on_replay():
    plan = mapped("timestamp")
    docs = plan.docs
    (concept,) = [c for d in docs.values() for c in d.get("ontology", [])]
    concept["extends"] = ["String"]
    replay = NativePlan(
        docs,
        plan.claims,
        True,
        zone_b_catalog=plan.zone_b_catalog,
        document_texts=plan.document_texts,
    )
    with pytest.raises(PlanBlocker, match="类型"):
        replay.build()
    assert concept["extends"] == ["String"]


def test_b1_type_without_comment_is_not_a_label():
    table = _table("orders", "project-a", SNAPSHOT, "hive.dw.dm_orders_d")
    columns = json.loads(table.columns_json)
    columns[0]["data_type"] = "TIMESTAMP(3)"
    table.columns_json = json.dumps(columns)
    with _committed(_config("project-a"), _batch(SNAPSHOT, "project-a"), table) as db:
        catalog = PinnedZoneBCatalog.from_session(db, "project-a", SNAPSHOT)
        proof = catalog.resolve_table(table.table_fqn)
        assert proof.column_label("order_id") is None and not proof.has_column_labels()
        assert proof.column_type("ORDER_ID") == "timestamp(3)"
        assert proof.model_copy(update={"snapshot_ref": "other"}).column_type("order_id") is None


@pytest.mark.parametrize("types", [("int", "decimal"), ("decimal", "int")])
def test_reviewed_decimal_rejects_mixed_families(types):
    original = mapped("decimal", "decimal")
    before = json.dumps(original.docs)
    with pytest.raises(PlanBlocker) as error:
        mapped(*types, before=original.docs)
    assert error.value.code == "MAPPING_TYPE_CONFLICT" and json.dumps(original.docs) == before


def test_reviewed_decimal_allows_consistent_integer_widening_without_mutation():
    original = mapped("decimal", "decimal")
    before = json.dumps(original.docs)
    replay = mapped("int", "bigint", before=original.docs)
    assert all(c.mapping_refs for c in replay.claims)
    assert json.dumps(original.docs) == before and replay.docs == original.docs


def test_conflicting_types_are_not_coerced():
    with pytest.raises(PlanBlocker, match="类型"):
        mapped("timestamp", "decimal")


@pytest.mark.parametrize(
    "names,outcome,reason",
    [(["Missing"], "absent", "未找到"), (["Level", "Time"], "ambiguous", "多个")],
)
def test_reference_failure_explains_resolution(names, outcome, reason):
    link = narrative("reference", target="Index", metric_names=names, line=3)
    plan = NativePlan(
        {}, [narrative("process"), narrative("process", target="Time", line=2), link], True
    )
    with pytest.raises(PlanBlocker) as error:
        plan.build()
    assert error.value.code == "DEPENDENCY_AMBIGUOUS"
    assert error.value.reference_resolution == outcome
    assert str(error.value).startswith("引用专题不存在或不唯一（") and reason in str(error.value)


def test_collective_row_with_competing_scopes_is_not_owned():
    row = "| 甲类 | col_a、col_b | 甲项说明 |"
    doc = "| 分类 | 代表字段 | 说明 |\n|---|---|---|\n" + row
    peers = [claim("definition", row, 3, applicable_scope=scope) for scope in ("甲段", "乙段")]
    plan = NativePlan({}, peers, True, document_texts={PAIR: doc})
    plan.build()
    assert not plan.docs


@pytest.mark.parametrize("tag", ["project_id", "release_id"])
def test_process_cannot_borrow_conflicting_origin(tag):
    owner = item("definition", "Level describes a group", 1)
    process = narrative("process", "Start.", 2)
    owner.sources[0].anchor[tag] = "first"
    process.sources[0].anchor[tag] = "second"
    standalone(owner, process)
    assert not process.topic_owners


def test_process_topic_is_separate_from_explanatory_notes():
    owner = claim("definition", "甲项属性", 1)
    note = claim("boundary", "解读说明：介绍名称沿革。", 2)
    process = narrative("process", "先登记，再提交。", target="指标甲", line=3)
    process.statement = process.statement.model_copy(
        update={"business_domain": "甲类", "applicable_scope": "变体分类"}
    )
    process.sources[0].anchor["project_id"] = "demo"
    plan = standalone(owner, note, process)
    assert process.topic_owners == note.topic_owners and len(process.topic_owners) == 1
    assert process.ref != note.ref and len(plan.bindings) == 2


def test_unowned_note_does_not_borrow_another_scope():
    owner = claim("definition", "甲项属性", 1)
    note = claim("boundary", "解读说明：介绍名称沿革。", 2, applicable_scope="其他")
    plan = standalone(owner, note)
    assert not note.topic_owners and note.destination == "rule" and not plan.bindings


def test_variant_note_attaches_to_metric_with_proved_owner():
    note = "变体说明：用于解释名称沿革。"
    plan = build(grain=True, extra=note, kind="boundary", scope="变体分类")
    metric, peer = plan.claims[0], plan.claims[-1]
    assert metric.destination == "metric" and peer.topic_owners == [metric.ref]
    assert peer.ref in str(plan.assets[metric.ref].payload["knowledge_refs"])
    assert not list(validate_tree(plan.docs, "warehouse"))
    # Replaying unchanged metric + explanatory note against published docs reuses cleanly.
    fresh = build(grain=True, extra=note, kind="boundary", scope="变体分类")
    replay = NativePlan(
        plan.docs,
        fresh.claims,
        True,
        zone_b_catalog=plan.zone_b_catalog,
        document_texts=plan.document_texts,
        sql_variant_evidence=plan.sql_variant_evidence,
    )
    replay.build()
    assert replay.claims[0].destination == "reuse"
    assert replay.claims[-1].destination == "reuse"
    assert not replay.review_blockers


def test_generated_timestamp_cannot_authorize_provenance_skip():
    generated = claim("definition", "生成时间：2025-01-01", 1)
    fingerprint = claim("definition", "fingerprint: fp_abc123", 2)
    plan = standalone(generated, fingerprint)
    assert not plan.docs
    assert generated.destination == "review_blocker"
    assert fingerprint.destination == "review_blocker"


def test_fenced_dictionary_example_is_rejected():
    doc = (
        "```markdown\n"
        "# 其他指标\n"
        "## 筛选值分布\n"
        "| 分类 | 代表字段 | 说明 |\n"
        "|---|---|---|\n"
        "| 甲类 | col_a、col_b | 甲项说明 |\n"
        "```"
    )
    row = claim("definition", "| 甲类 | col_a、col_b | 甲项说明 |", 6)
    plan = NativePlan({}, [row], True, document_texts={PAIR: doc})
    plan.build()
    assert not plan.docs and row.destination == "review_blocker"


@pytest.mark.parametrize("caption", ["治理说明", "变体说明", "口径说明"])
def test_associated_note_keeps_enforceable_boundary_structured(caption):
    owner = claim("definition", "甲项属性", 1)
    note = claim("boundary", caption + "：用于解释名称沿革。", 2)
    constraint = claim("boundary", caption + "：仅限甲项。", 3)
    plan = standalone(owner, note, constraint)
    assert note.destination == "topic" and len(note.topic_owners) == 1
    assert constraint.destination == "rule" and owner.destination == "rule"
    assert plan.bindings[0].source_evidence_refs == list(note.spans())
    assert note.ref in str(next(d for d in plan.docs.values() if "ontology" in d))
    assert not list(validate_tree(plan.docs, "warehouse"))


def _merged_run(db, context, task, target, *rules):
    frozen, user, version = context
    run = _new_run(db, user, task, frozen, target=target)
    run.phase = "merged"
    for rule in rules:
        add_document(db, run, version, rule.assertion, formula_only=True)
    rows = sorted(
        db.scalars(select(draft.Evidence).filter_by(run_id=run.run_id)),
        key=lambda row: row.anchor["start_line"],
    )
    for row, rule in zip(rows, rules, strict=True):
        row.rules = [
            dict(
                row.rules[0],
                rule=rule.model_dump(),
                fingerprint=semantic_fingerprint(rule),
                destination="rule",
            )
        ]
    db.flush()
    return run


def test_provenance_skip_and_explanatory_topic_pass_coverage_and_approval(warehouse, sources):
    owner = statement("甲", assertion="甲项属性")
    prov = statement("甲", assertion="- fingerprint: `fp_abc123`")
    note = statement("甲", statement_type="boundary", assertion="变体说明：用于解释名称沿革。")
    other = statement("甲", assertion="甲项另一属性")
    enforce = statement("甲", statement_type="boundary", assertion="变体说明：仅限甲项。")
    body = "\n".join(r.assertion for r in (owner, prov, note, other, enforce))
    context = _publish_release(warehouse, body, owner.assertion)
    with warehouse[2].begin() as db:
        run = _merged_run(db, context, "w21g-e2e", "甲", owner, prov, note)
        draft.materialize(db, run, settings=warehouse[0].app.state.settings, user_id=run.user_id)
        db.flush()
        assert run.proposal_id, run.blocker
        stats = ledger.coverage(db, run.run_id)
        assert not stats["blocked"], stats
        assert stats["routed_statements"] == stats["required_statements"] == 3
        proposal = db.get(draft.DistillationProposal, run.proposal_id)
        assert ledger.reviewed_runs(db, proposal) == [run]
        draft.check_routes(db, proposal, [run])

        rows = sorted(
            db.scalars(select(draft.Evidence).filter_by(run_id=run.run_id)),
            key=lambda row: row.anchor["start_line"],
        )
        # Tampering a non-provenance definition to skip fails both coverage and approval.
        orig_prov = rows[1].rules
        rows[1].rules = [
            dict(
                orig_prov[0],
                rule=other.model_dump(),
                fingerprint=semantic_fingerprint(other),
                destination="skip",
                target_ref="",
            )
        ]
        db.flush()
        assert ledger.coverage(db, run.run_id)["blocked"]
        with pytest.raises(AppError):
            draft.check_routes(db, proposal, [run])
        rows[1].rules = orig_prov

        # Tampering an enforceable boundary to topic fails both coverage and approval.
        orig_note = rows[2].rules
        rows[2].rules = [
            dict(
                orig_note[0],
                rule=enforce.model_dump(),
                fingerprint=semantic_fingerprint(enforce),
                destination="topic",
            )
        ]
        db.flush()
        assert ledger.coverage(db, run.run_id)["blocked"]
        with pytest.raises(AppError):
            draft.check_routes(db, proposal, [run])
