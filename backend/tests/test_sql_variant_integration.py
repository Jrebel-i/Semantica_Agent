"""Pinned warehouse SQL variants, native candidates and human review."""

import json
import re
from types import SimpleNamespace

import pytest
from native_adp_helpers import REVIEW, data
from sqlalchemy import select
from test_document_snapshots import confirm, stage
from test_frozen_sources import publish
from test_native_knowledge_topics import decide
from test_native_knowledge_topics import sources as sources
from test_review_batch import decision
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
from semantica_agent.modules.distillation.native_plan import Claim, NativePlan
from semantica_agent.modules.distillation.sql_variant_admission import (
    PinnedZoneBCatalog,
    SqlVariantEvidence,
    prove_sql_variant,
    stable_variant_metric_ref,
)
from semantica_agent.modules.distillation.sql_variant_plan import extract_sql_variant_evidence
from semantica_agent.modules.distillation.synthesis_draft import check_routes, materialize
from semantica_agent.modules.distillation.usecases import verify_review_evidence
from semantica_agent.modules.documents.models import ZoneADocumentVersion
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.semantics.ledger import analyze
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
    anchor = dict(doc_id=doc, version_id="v1", start_line=line, end_line=line)
    return Claim(statement, [SimpleNamespace(anchor=anchor)])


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
    client, gateway, factory, root = warehouse
    for name, budget in list(client.app.state.settings.platform_model_budgets.items()):
        if budget.window < 48000:
            client.app.state.settings.platform_model_budgets[name] = budget.model_copy(
                update={"window": 48000}
            )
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
    batch = data(client.post(BASE + "/trigger"))["batch_id"]
    with factory() as db:
        rows = list(db.scalars(select(ZoneBTableSnapshot).filter_by(batch_id=batch)))
        publish_tables(root, json.loads(db.get(DtbPullBatch, batch).manifest_json), rows)
    data(client.post(f"{BASE}/batches/{batch}/confirm-import"))
    task = stage(client, f"\n统计范围。\n{formula}\n{document}\n## 补充\n", "proj_dw")
    version = confirm(client, client.app.state.settings, task)
    params = publish(client, "proj_dw")
    return freeze_sources(**params), params["user_id"], version["version_id"]


def merged_run(db, context, task="first", formula=FORMULA):
    frozen, user, version = context
    run = create(db, user_id=user, task_id=task, frozen=frozen, target="合计", source="migration")
    run.phase = "merged"
    add_document(db, run, version, formula)
    return run


def add_document(db, run, version, formula=FORMULA, *, formula_only=False):
    doc = db.get(ZoneADocumentVersion, version)
    for kind, text, destination in [
        ("formula", formula, "metric_candidate"),
        ("filter", FILTER, "rule"),
        ("definition", DIMENSION, "rule"),
    ]:
        if text not in doc.normalized_text or (formula_only and kind != "formula"):
            continue
        line = doc.normalized_text.splitlines().index(text) + 1
        rule = claim(kind, text, target=run.target).statement
        key = semantic_fingerprint(rule)
        anchor = dict(
            project_id=run.project_id,
            doc_id=doc.doc_id,
            version_id=version,
            parser_version=doc.parser_version,
            section_id=json.loads(doc.lines_json)[line - 1]["section_id"],
            start_line=line,
            end_line=line,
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


@pytest.mark.parametrize("mixed", [False, True])
def test_same_formula_fingerprint_remains_scoped_to_its_document(warehouse, sources, mixed):
    client = warehouse[0]
    other = DOCUMENT.replace("'A'", "'B'")
    business = "Net = Sales - Refunds"
    if mixed:
        other = other.replace("- EventID", "未核实") + f"\n## 业务\n{business}\n"
    task = stage(client, f"\n统计范围。\n{FORMULA}\n{other}\n## 补充\n", "proj_dw", "other.md")
    second = confirm(client, client.app.state.settings, task)
    context = setup_release(warehouse)
    with warehouse[2]() as db:
        run = merged_run(db, context)
        add_document(db, run, second["version_id"])
        if mixed:
            peer = create(
                db,
                user_id=run.user_id,
                task_id=run.task_id,
                frozen=run.frozen,
                target="Net",
                source="migration",
            )
            peer.phase = "merged"
            add_document(db, peer, second["version_id"], business, formula_only=True)
        materialize(db, run, settings=client.app.state.settings, user_id=run.user_id)
        summary = coverage(db, run.run_id)
        assert run.proposal_id and not summary["blocked"]
        if mixed:
            assert coverage(db, peer.run_id)["destinations"] == {"review_blocker": 1}
            assert peer.proposal_id == run.proposal_id
            assert len(list(db.scalars(select(DistillationProposal)))) == 1
            assert summary["destinations"] == {"review_blocker": summary["required_statements"]}
            for row in db.scalars(select(Evidence).filter_by(run_id=run.run_id)):
                for link in row.rules:
                    assert not any(link[k] for k in ("target_ref", "paragraph", "paragraph_sha256"))
        pid = run.proposal_id
        db.commit()
    item = data(client.get(f"{REVIEW}/items/{pid}"))
    if mixed:
        assert item["files"] == [] and item["impact_summary"]["review_only_blocker"]
        assert decide(client, item).json()["code"] == "DISTILL_REVIEW_ONLY_BLOCKED"
    else:
        (model,) = [f["structured_doc"] for f in item["files"] if f["layer"] == "semantic"]
        metrics = model["datasets"][0]["metrics"]
        assert {m["nonportable_extensions"][0]["data"]["ref"] for m in metrics} == {
            stable_variant_metric_ref("统计", "合计", [f"category = '{v}'"]) for v in "AB"
        }
        assert data(decide(client, item))["status"] == "approved"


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


def test_materialize_native_candidate_and_manual_approval(warehouse, sources):
    context = setup_release(warehouse)
    item = propose(warehouse, context)
    assert item["status"] == "pending_review"
    docs = {f["file_path"]: f["structured_doc"] for f in item["files"]}
    assert len(docs) == 2, item["impact_summary"]
    assert not list(validate_tree(docs, "warehouse"))
    (model,) = [doc for path, doc in docs.items() if path.startswith("semantic_models/")]
    (topic,) = [doc for path, doc in docs.items() if path.startswith("knowledge/")]
    assert ">=90% fixed" in topic["markdown"]
    (binding,) = item["impact_summary"]["topic_evidence"]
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
        ("MULTI_SOURCE_UNSUPPORTED", DOCUMENT.replace("- `", "- demo.other\n- `")),
        ("FILTER_REJECTED", DOCUMENT.replace("category = 'A' |", "category = 'A'; |")),
    ],
)
def test_review_only_stays_blocked_and_can_be_rejected(warehouse, sources, code, document):
    client = warehouse[0]
    context = setup_release(warehouse, document)
    item = propose(warehouse, context)
    assert item["status"] == "pending_review" and item["files"] == []
    impact = item["impact_summary"]
    assert impact["review_only_blocker"] and code in impact["blocker_codes"]
    diagnostics = impact["sql_variant_diagnostics"]
    assert all(set(b) == {"code", "message", "location", "target_ref"} for b in diagnostics)
    exposed = json.dumps([diagnostics, item["pending_items"]], ensure_ascii=False)
    for text in (FORMULA, "category =", "default scope", "absent", "start_line", "doc_id"):
        assert text not in exposed
    assert item["evidence_items"] and all(
        a["doc_id"] and a["version_id"] and a["start_line"] and not a["excerpt"]
        for a in item["evidence_items"]
    )
    assert propose(warehouse, context, "repeat")["proposal_id"] == item["proposal_id"]
    path = f"{REVIEW}/items/{item['proposal_id']}"
    pending = item["pending_items"]
    assert pending and all(i["required"] and i["status"] == "UNRESOLVED" for i in pending)
    for i in pending:
        i.update(status="RESOLVED", resolution_note="已复核")
    for revision in [1, 2]:
        if revision == 2:
            item = data(
                client.patch(path + "/draft", json=dict(expected_revision=1, pending_items=pending))
            )
            assert item["impact_summary"] == impact
        response = decide(client, item)
        assert (
            response.status_code == 409 and response.json()["code"] == "DISTILL_REVIEW_ONLY_BLOCKED"
        ), response.text
    rejected = client.post(
        path + "/decide", json=dict(action="reject", expected_revision=2, comment="缺少依据")
    )
    assert rejected.status_code == 200, rejected.text
    with warehouse[2]() as db:
        assert len(list(db.scalars(select(DistillationProposal)))) == 1
        assert db.scalar(select(ZoneCFile)) is None


def test_metadata_missing_physical_binding_creates_pending_metric(warehouse, sources):
    context = setup_release(warehouse, DOCUMENT.replace("demo.events", "demo.absent"))
    item = propose(warehouse, context)
    assert item["files"]
    assert not item["impact_summary"].get("review_only_blocker")
    assert any(file["file_path"].startswith("ontology/") for file in item["files"])
    assert any(file["file_path"].startswith("knowledge/") for file in item["files"])


def test_metadata_missing_formula_column_creates_pending_metric(warehouse, sources):
    context = setup_release(warehouse, DOCUMENT.replace("category =", "absent ="))
    item = propose(warehouse, context)
    assert item["files"]
    assert not item["impact_summary"].get("review_only_blocker")


def test_review_blocker_rejects_files_batch_and_direct_route_check(warehouse, sources):
    client = warehouse[0]
    item = propose(warehouse, setup_release(warehouse, DOCUMENT.replace("- EventID", "未知")))
    pid = item["proposal_id"]
    path = f"{REVIEW}/items/{pid}/draft"
    model = dict(
        file_path="semantic_models/demo.semantic_model.yaml",
        operation="create",
        structured_doc=existing_model(),
    )
    for files in ([], [model]):
        response = client.patch(path, json=dict(expected_revision=1, files=files))
        assert (
            response.status_code == 409 and response.json()["code"] == "DISTILL_REVIEW_ONLY_BLOCKED"
        )
    batch_items = data(client.post(f"{REVIEW}/batch-decision", json=dict(items=[decision(item)])))[
        "items"
    ]
    assert len(batch_items) == 1
    assert batch_items[0]["proposal_id"] == pid
    assert batch_items[0]["ok"] is False
    assert batch_items[0]["code"] == "DISTILL_REVIEW_ONLY_BLOCKED"
    assert data(client.get(f"{REVIEW}/items/{pid}"))["status"] == "pending_review"
    with warehouse[2]() as db:
        proposal = db.get(DistillationProposal, pid)
        run = db.scalar(select(Run).filter_by(proposal_id=pid))
        with pytest.raises(AppError) as blocked:
            check_routes(db, proposal, [run])
        assert blocked.value.status_code == 409 and blocked.value.code == "SYNTHESIS_UNRESOLVED"


def test_blocker_digest_and_rejected_duplicate(warehouse, sources):
    client = warehouse[0]
    context = setup_release(warehouse, DOCUMENT.replace("category =", "unsafe = 'A'; AND absent ="))
    item = propose(warehouse, context)
    pid = item["proposal_id"]
    assert len(item["pending_items"]) == 1
    assert re.fullmatch("pnd_[0-9a-f]{12}", item["pending_items"][0]["item_id"])
    with warehouse[2]() as db:
        rev = db.scalar(select(DistillationRevision).filter_by(proposal_id=pid))
        impact = verify_review_evidence(rev)
        for key, value in (
            ("sql_variant_diagnostics", []),
            ("blocker_codes", []),
            ("review_only_blocker", False),
        ):
            rev.impact_summary_json = json.dumps(dict(impact, **{key: value}))
            with pytest.raises(AppError) as error:
                verify_review_evidence(rev)
            assert error.value.code == "EVIDENCE_HASH_MISMATCH"
    data(
        client.post(
            f"{REVIEW}/items/{pid}/decide",
            json=dict(action="reject", expected_revision=1, comment="缺少依据"),
        )
    )
    with pytest.raises(AppError) as duplicate:
        propose(warehouse, context, "repeat")
    assert duplicate.value.status_code == 409
    assert duplicate.value.code == "DISTILL_DUPLICATE_REJECTED_EVIDENCE"


@pytest.mark.parametrize("change", ["source", "field", "grain"])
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
            else:
                dataset["nonportable_extensions"][0]["data"]["grain"] = ["category"]
        else:
            edit["yaml_content"] = file["yaml_content"]
        files.append(edit)
    path = f"{REVIEW}/items/{item['proposal_id']}/draft"
    revised = data(client.patch(path, json=dict(expected_revision=1, files=files)))
    response = decide(client, revised)
    assert response.status_code == 409 and response.json()["code"] == "SYNTHESIS_UNRESOLVED", (
        response.text
    )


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
def test_restricted_variants_require_review(restriction):
    parent = claim()
    parent.statement = parent.statement.model_copy(update=restriction)
    plan = NativePlan(
        {}, [parent], True, zone_b_catalog=pinned(), document_texts={("a", "v1"): DOCUMENT}
    )
    assert plan.build() == [] and parent.destination == "review_blocker"
    assert plan.review_blockers[0]["code"] == "UNSUPPORTED_RESTRICTIONS"
    assert plan.review_blockers[0]["location"] == "restrictions"


SINGLE_TABLE = f"## 涉及表\n- {TABLE}\n## 粒度\n- EventID\n"


def test_filter_and_dimension_are_owned_by_one_target_only():
    a, b = claim(target="Sales"), claim(target="Refunds")
    sibling = claim("filter", FILTER, target="Refunds")
    dimension = claim("definition", DIMENSION, target="事件")
    dimension.statement = dimension.statement.model_copy(update={"object": "Sales"})
    prose = claim("filter", "仅计入有效订单", target="Sales")
    ev, peers = extract_sql_variant_evidence(a, [a, b, sibling, prose], SINGLE_TABLE)
    assert not peers and not ev.required_filters
    plan = NativePlan(
        {},
        [b, a, sibling, dimension],
        True,
        zone_b_catalog=pinned(),
        document_texts={
            ("a", "v1"): SINGLE_TABLE + "## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n" + FILTER
        },
    )
    plan.build()
    assert a.ref == dimension.ref == stable_variant_metric_ref("统计", "Sales")
    assert b.ref == sibling.ref == stable_variant_metric_ref("统计", "Refunds", ["category = 'A'"])


@pytest.mark.parametrize("kind,text", [("filter", FILTER), ("boundary", DIMENSION)])
def test_ambiguous_sibling_blocks_all_competing_formulas(kind, text):
    group = [claim(target="Sales"), claim(target="Refunds"), claim(kind, text)]
    plan = NativePlan(
        {}, group, True, zone_b_catalog=pinned(), document_texts={("a", "v1"): SINGLE_TABLE}
    )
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
    plan = NativePlan(
        {},
        [net, sales, refunds, scenario, owner],
        True,
        zone_b_catalog=pinned(),
        document_texts={("a", "v1"): SINGLE_TABLE},
    )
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
    note = "| | 限自然月核算 |"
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


def test_note_only_filter_cell_stays_descriptive():
    document = DOCUMENT.replace(FILTER, "|| default scope >=90% fixed |")
    ev, _ = extract_sql_variant_evidence(claim(), [], document)
    assert ev.required_filters == []
    assert ev.explanatory_notes == ["default scope >=90% fixed"]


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


def test_dimension_needs_unique_existing_concept_and_mapping():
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
    plan = NativePlan(
        {"semantic_models/demo.semantic_model.yaml": model},
        group,
        True,
        zone_b_catalog=pinned(),
        document_texts={("a", "v1"): DOCUMENT},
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
        with pytest.raises(AppError) as error:
            materialize(db, run, settings=warehouse[0].app.state.settings, user_id=run.user_id)
        assert error.value.status_code == 409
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
    plan = NativePlan(
        {},
        [claim(), filter_with_exc],
        True,
        zone_b_catalog=pinned(),
        document_texts={("a", "v1"): DOCUMENT},
    )
    assert plan.build() == []
    assert [b["code"] for b in plan.review_blockers] == ["UNSUPPORTED_RESTRICTIONS"]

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
    with pytest.raises(ValueError, match="概念"):
        cross_plan.build()
    metrics = [
        m
        for model in cross_plan.docs.values()
        if isinstance(model, dict)
        for ds in model.get("datasets", [])
        for m in ds.get("metrics", [])
    ]
    sales_metric = next(m for m in metrics if m["display_name"] == "Sales")
    assert "required_filters" not in sales_metric["nonportable_extensions"][0]["data"]


def test_empty_grain_section_negated_example_and_missing_lines_provenance():
    single = f"## 涉及表\n- {TABLE}\n## 粒度\n"
    sales = claim(target="Sales", text="SUM(amount)")
    sales.statement = sales.statement.model_copy(update={"grain": "EventID"})
    empty_grain_plan = NativePlan(
        {},
        [sales],
        True,
        zone_b_catalog=pinned(),
        document_texts={("a", "v1"): single},
    )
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
    plan = NativePlan(
        {},
        [negated_sales, negated_filter],
        True,
        zone_b_catalog=pinned(),
        document_texts={("a", "v1"): negated_doc},
    )
    plan.build()
    assert not plan.review_blockers
    (model,) = [doc for path, doc in plan.docs.items() if path.startswith("semantic_models/")]
    (metric,) = model["datasets"][0]["metrics"]
    assert metric["nonportable_extensions"][0]["data"]["required_filters"] == ["category = 'A'"]
    assert plan.bindings


def test_cross_batch_business_dependency_and_mixed_scenario_with_blocked_variant():
    single = f"## 涉及表\n- {TABLE}\n## 粒度\n- EventID\n"
    first = NativePlan(
        {},
        [claim(target="Sales", text="SUM(amount)")],
        True,
        zone_b_catalog=pinned(),
        document_texts={("a", "v1"): single},
    )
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
    mixed_plan = NativePlan(
        {},
        [blocked_sales, scenario_claim],
        True,
        zone_b_catalog=pinned(),
        document_texts={("a", "v1"): f"## 涉及表\n- {TABLE}\n## 粒度\n"},
    )
    assert mixed_plan.build() == []
    assert [b["code"] for b in mixed_plan.review_blockers] == ["GRAIN_UNPROVEN"]
    assert blocked_sales.destination == "review_blocker"
    assert scenario_claim.destination == "review_blocker"


def test_empty_zone_b_grain_candidates_admits_single_table_variant_without_extension(
    warehouse, sources
):
    _, _, factory, _ = warehouse
    no_grain_doc = DOCUMENT.split("## 物理粒度")[0]
    context = setup_release(warehouse, document=no_grain_doc, grain="")
    item = propose(warehouse, context)
    assert item["status"] == "pending_review"
    docs = {f["file_path"]: f["structured_doc"] for f in item["files"]}
    assert not list(validate_tree(docs, "warehouse"))
    (model,) = [doc for path, doc in docs.items() if path.startswith("semantic_models/")]
    (dataset,) = model["datasets"]
    assert "nonportable_extensions" not in dataset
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
        assert assets[f"dataset:{model['name']}.{dataset['name']}"].sql_eligible is True
        metric_ref = dataset["metrics"][0]["nonportable_extensions"][0]["data"]["ref"]
        assert assets[metric_ref].sql_eligible is True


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
    empty_b_catalog = PinnedZoneBCatalog.from_tables(
        [
            dict(
                table_fqn=TABLE,
                columns=["Amount", "ExtraAmt", "Category", "EventID", "DayKey"],
                grain_candidates=[],
                partition_columns=["DayKey"],
            )
        ],
        b_snapshot_ref="snapshot",
    )
    model = existing_model()
    no_grain_doc = f"## 涉及表\n- `{TABLE}`\n"
    second = claim(target="Extra", text="SUM(ExtraAmt)")
    plan = NativePlan(
        {"semantic_models/demo.semantic_model.yaml": model},
        [second],
        True,
        zone_b_catalog=empty_b_catalog,
        document_texts={("a", "v1"): no_grain_doc},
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
        zone_b_catalog=empty_b_catalog,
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
        zone_b_catalog=empty_b_catalog,
        document_texts={("a", "v1"): no_grain_doc},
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
    plan1 = NativePlan(
        {},
        [first],
        True,
        zone_b_catalog=pinned(),
        document_texts={("a", "v1"): missing_doc},
    )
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
    plan_reuse = NativePlan(
        plan1.docs,
        [same_again],
        True,
        zone_b_catalog=pinned(),
        document_texts={("a", "v1"): missing_doc},
    )
    assert plan_reuse.build() == []
    assert same_again.destination == "reuse" and same_again.ref == pm1["ref"]

    other_scope = make_claim("变体B", doc="b", text="SUM(OtherAmount)")
    plan_coexist = NativePlan(
        plan1.docs,
        [other_scope],
        True,
        zone_b_catalog=pinned(),
        document_texts={("b", "v1"): missing_doc},
    )
    assert plan_coexist.build()
    assert not list(validate_tree(plan_coexist.docs, "warehouse"))
    pms = plan_coexist.docs[ont_path]["annotations"]["semantica"]["pending_metrics"]
    assert len(pms) == 2 and pms[0]["ref"] != pms[1]["ref"]

    legacy_docs = json.loads(json.dumps(plan1.docs))
    legacy_docs[ont_path]["annotations"]["semantica"]["pending_metrics"][0]["scope"] = "变体A"
    legacy_other = make_claim("变体B", doc="b", text="SUM(OtherAmount)")
    legacy_plan = NativePlan(
        legacy_docs,
        [legacy_other],
        True,
        zone_b_catalog=pinned(),
        document_texts={("b", "v1"): missing_doc},
    )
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
