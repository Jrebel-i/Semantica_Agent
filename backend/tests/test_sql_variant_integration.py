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
    anchor = dict(project_id="demo", doc_id=doc, version_id="v1", start_line=line, end_line=line)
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
    frozen, user, version = setup_release(warehouse, document, assignment)
    with factory.begin() as db:
        run = create(
            db, user_id=user, task_id="group", frozen=frozen, target="合计", source="migration"
        )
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
        assert any(
            len(t["source_evidence_refs"]) == 3 for t in item["impact_summary"]["topic_evidence"]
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
            run = create(
                db,
                user_id=user,
                task_id=str(initial),
                frozen=frozen,
                target="合计",
                source="migration",
            )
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
        (topic,) = item["impact_summary"]["topic_evidence"]
        assert len(expected) == (1 if initial else 2)
        assert {s["start_line"] for s in topic["source_evidence_refs"]} == expected
        assert {s["start_line"] for s in item["evidence_items"]} == expected
        if initial:
            commit(client, item)
            frozen = freeze_sources(**publish(client, "proj_dw"))
        else:
            assert item["impact_summary"]["evidence_only"]
            assert data(decide(client, item))["commit_status"] == "evidence_only"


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
        plan = NativePlan(
            docs,
            [meta, formula],
            True,
            zone_b_catalog=pinned(),
            document_texts={("a", "v1"): SINGLE_TABLE},
        )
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
    plan = NativePlan(
        {}, claims, True, zone_b_catalog=pinned(), document_texts={("a", "v1"): SINGLE_TABLE}
    )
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
    plan = NativePlan(
        {},
        [meta, _metric_claim()],
        True,
        zone_b_catalog=pinned(),
        document_texts={("a", "v1"): SINGLE_TABLE},
    )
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


@pytest.mark.parametrize(
    "predicate",
    [
        "zx LIKE 'Q%'",
        "zx ILIKE 'q%'",
        "zx BETWEEN 1 AND 4",
        "zx IS NULL",
        "zx IS NOT NULL",
        "zx IN (1,2)",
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
    ],
)
@pytest.mark.parametrize("kind", ["filter", "definition", "process"])
def test_physical_predicates_never_enter_business_assets_or_topics(predicate, kind):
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
    plan = NativePlan(
        {}, claims, True, zone_b_catalog=pinned(), document_texts={("a", "v1"): document}
    )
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
def test_variant_blocks_sql_in_public_description_components(component, missing):
    item = _metric_claim(**{component: "范围 zx IS NOT NULL"})
    document = SINGLE_TABLE.replace(TABLE, "hive.demo.absent") if missing else SINGLE_TABLE
    plan = NativePlan(
        {}, [item], True, zone_b_catalog=pinned(), document_texts={("a", "v1"): document}
    )
    assert plan.build() == [] and plan.review_blockers
    assert item.destination == "review_blocker" and not plan.docs


def test_shorthand_cannot_be_published_as_a_filter_note():
    document = (
        SINGLE_TABLE
        + "## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n| Category = 'A' | `SUM(...)` |"
    )
    plan = NativePlan(
        {}, [_metric_claim()], True, zone_b_catalog=pinned(), document_texts={("a", "v1"): document}
    )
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


def test_equivalent_wrappers_plan_one_metric_against_existing_mapping():
    docs = _mapped_docs()
    fields = dict(business_domain="demo", precision="整数", grain="eventid")
    wrapper = _metric_claim(text="| 聚合方式 | `SUM(amount)` |", formula="SUM(amount)", **fields)
    assignment = _metric_claim(text="合计 = SUM(amount)", **fields)
    plan = NativePlan(docs, [wrapper, assignment], True)
    plan.build()
    assert wrapper.destination == assignment.destination == "metric"
    assert wrapper.ref == assignment.ref and wrapper.ref
    dataset = plan.docs["semantic_models/demo.semantic_model.yaml"]["datasets"][0]
    (metric,) = dataset["metrics"]
    assert metric["expression"] == {"sql": "SUM(amount)"}
    assert metric["description"].startswith("合计 = SUM(amount)")
    assert not list(validate_tree(plan.docs, "warehouse"))


def test_cross_document_assignments_construct_one_mapped_metric():
    fields = dict(business_domain="demo", precision="整数", grain="eventid")
    first = _metric_claim(text="合计=SUM(amount)", **fields)
    second = _metric_claim(text="合计 = SUM(amount)", **fields)
    second.sources[0].anchor["doc_id"] = "b"
    plan = NativePlan(_mapped_docs(), [first, second], True)
    plan.build()
    assert first.destination == second.destination == "metric"
    assert first.ref == second.ref and first.ref
    dataset = plan.docs["semantic_models/demo.semantic_model.yaml"]["datasets"][0]
    (metric,) = dataset["metrics"]
    assert metric["expression"] == {"sql": "SUM(amount)"}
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
    assert cross_plan.build() == []
    assert not cross_plan.docs and not cross_plan.physical and not cross_plan.bindings
    assert refunds_filter.destination == "review_blocker"
    assert [b["code"] for b in cross_plan.review_blockers] == ["BUSINESS_RULE_UNSUPPORTED"]
    from semantica_agent.modules.distillation.sql_variant_plan import document_variants

    variants, _ = document_variants([sales, refunds_filter], where, {}, {}, all_targets={"refunds"})
    assert len(variants) == 1 and not variants[0].evidence.required_filters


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


def test_fullwidth_filter_header_preserves_mandatory_filter_and_unknown_header_blocks():
    for label in ("业务默认筛选(≥90%固定)", "业务默认筛选（≥９０％固定）"):
        fullwidth = (
            SINGLE_TABLE
            + "## WHERE 过滤条件\n| ｆｉｌｔｅｒ | type |\n|---|---|\n"
            + f"| Category = 'B' | {label} |\n"
        )
        ev, _ = extract_sql_variant_evidence(claim(), [], fullwidth)
        assert ev.required_filters == ["Category = 'B'"]
        plan = NativePlan(
            {},
            [_metric_claim()],
            True,
            zone_b_catalog=pinned(),
            document_texts={("a", "v1"): fullwidth},
        )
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
    not_plan = NativePlan(
        {},
        [_metric_claim()],
        True,
        zone_b_catalog=pinned(),
        document_texts={("a", "v1"): not_sep},
    )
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
    prose_default_plan = NativePlan(
        {},
        [_metric_claim()],
        True,
        zone_b_catalog=pinned(),
        document_texts={
            ("a", "v1"): SINGLE_TABLE + "## WHERE 过滤条件\n- 默认范围 >=90%\n",
        },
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
        note_only_plan = NativePlan(
            {},
            [_metric_claim()],
            True,
            zone_b_catalog=pinned(),
            document_texts={("a", "v1"): bad_note_doc},
        )
        assert (
            note_only_plan.build() == []
            and note_only_plan.review_blockers
            and not note_only_plan.docs
        )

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
        blocked = NativePlan(
            {},
            [_metric_claim()],
            True,
            zone_b_catalog=pinned(),
            document_texts={("a", "v1"): bad_doc},
        )
        assert blocked.build() == [] and blocked.review_blockers and not blocked.docs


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

    admitted_plan = NativePlan(
        docs,
        [first],
        True,
        zone_b_catalog=pinned(),
        document_texts={("a", "v1"): texts[("a", "v1")]},
    )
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
        run1 = create(
            db, user_id=user, task_id="init", frozen=frozen, target="合计", source="migration"
        )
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
        run_b = create(
            db, user_id=user, task_id="add_b", frozen=frozen_b, target="合计", source="migration"
        )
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
        run2 = create(
            db, user_id=user, task_id="v2", frozen=frozen, target="合计", source="migration"
        )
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
            (binding,) = plan.bindings
            assert {s.version_id for s in binding.source_evidence_refs} == {v2, v_b}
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
        run1 = create(
            db, user_id=user, task_id="init", frozen=frozen, target="合计", source="migration"
        )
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
        run2 = create(
            db, user_id=user, task_id="v_b1", frozen=frozen2, target="合计", source="migration"
        )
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
        run3 = create(
            db,
            user_id=user,
            task_id="v_b2",
            frozen=frozen3,
            target="合计",
            source="migration",
        )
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
        r1 = create(
            db, user_id=user, task_id="m1", frozen=frozen, target="指标甲", source="migration"
        )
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
        r2 = create(
            db, user_id=user, task_id="m2", frozen=frozen, target="指标乙", source="migration"
        )
        r2.phase = "merged"
        add_document(db, r2, v2, formula=f2, formula_only=True)
        materialize(db, r2, settings=client.app.state.settings, user_id=user)
        p2 = r2.proposal_id
    commit(client, data(client.get(f"{REVIEW}/items/{p2}")))
    frozen = freeze_sources(**publish(client, "proj_dw"))

    with factory.begin() as db:
        re1 = create(
            db, user_id=user, task_id="noop", frozen=frozen, target="指标甲", source="migration"
        )
        re2 = create(
            db, user_id=user, task_id="noop", frozen=frozen, target="指标乙", source="migration"
        )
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
        r1 = create(
            db, user_id=user, task_id="init_a", frozen=frozen, target="合计", source="migration"
        )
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
        r_b1 = create(
            db, user_id=user, task_id="add_b1", frozen=frozen_b1, target="合计", source="migration"
        )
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
        run_mix = create(
            db, user_id=user, task_id="switch", frozen=frozen, target="合计", source="migration"
        )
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

        run_excl_doc = create(
            db, user_id=user, task_id="excl_doc", frozen=frozen, target="合计", source="migration"
        )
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
            r_excl = create(db, user_id=user, task_id=src, frozen=frozen, target="合计", source=src)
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
        r_pure_skip = create(
            db,
            user_id=user,
            task_id="pure_skip",
            frozen=frozen,
            target="合计",
            source="b_zone_alignment",
        )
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

        run_excl_hist = create(
            db,
            user_id=user,
            task_id="excl_hist",
            frozen=frozen_b1,
            target="合计",
            source="migration",
        )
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
        r1 = create(
            db, user_id=user, task_id="init_a", frozen=frozen, target="合计", source="migration"
        )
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
        r_other = create(
            db,
            user_id=user,
            task_id="init_other",
            frozen=frozen,
            target="其他指标",
            source="migration",
        )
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
        run_worker = create(
            db,
            user_id=user,
            task_id="worker_freeze",
            frozen=frozen_c,
            target="合计",
            source="migration",
        )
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
        run_ns = create(
            db,
            user_id=user,
            task_id="fresh_skip_topic",
            frozen=frozen_c,
            target="新指标",
            source="migration",
        )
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
        assert created_ns is not None
        topic_ev = created_ns.impact_summary.get("topic_evidence", [])
        assert topic_ev
        frozen_lines = {
            s["start_line"] for row in topic_ev for s in row.get("source_evidence_refs", [])
        }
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
    frozen, user, v_a = setup_release(warehouse, doc_a)
    with factory.begin() as db:
        r1 = create(
            db, user_id=user, task_id="v1_a", frozen=frozen, target="合计", source="migration"
        )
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
        rb = create(
            db, user_id=user, task_id="v1_b", frozen=frozen, target="合计", source="migration"
        )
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
        ru1 = create(
            db, user_id=user, task_id="u1", frozen=frozen, target="待绑指标", source="migration"
        )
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
        r_multi_a = create(
            db,
            user_id=user,
            task_id="multi_freeze",
            frozen=frozen_all,
            target="合计",
            source="migration",
        )
        r_multi_u = create(
            db,
            user_id=user,
            task_id="multi_freeze",
            frozen=frozen_all,
            target="待绑指标",
            source="migration",
        )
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
        r_mix_a = create(
            db,
            user_id=user,
            task_id="cross_file_mix",
            frozen=frozen_all,
            target="合计",
            source="migration",
        )
        r_mix_new = create(
            db,
            user_id=user,
            task_id="cross_file_mix",
            frozen=frozen_all,
            target="跨文件新待绑",
            source="migration",
        )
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
        r_all = create(
            db, user_id=user, task_id="sc_all", frozen=frozen, target="合计", source="migration"
        )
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
        r_ch = create(
            db, user_id=user, task_id="sc_ch", frozen=frozen, target="合计", source="migration"
        )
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
        r_tv1 = create(
            db,
            user_id=user,
            task_id="tv_1",
            frozen=frozen,
            target="Total_Value",
            source="migration",
        )
        r_tv1.phase = "merged"
        _add_scoped(db, r_tv1, v_tv1, "Total_Value = SUM(amount)", "甲")
        materialize(db, r_tv1, settings=client.app.state.settings, user_id=user)
        p_tv1 = r_tv1.proposal_id
    commit(client, data(client.get(f"{REVIEW}/items/{p_tv1}")))
    frozen = freeze_sources(**publish(client, "proj_dw"))
    with factory.begin() as db:
        r_tv2 = create(
            db,
            user_id=user,
            task_id="tv_2",
            frozen=frozen,
            target="Total_Value",
            source="migration",
        )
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
            run = create(
                db,
                user_id=user,
                task_id=f"first_complete_{target_name}",
                frozen=frozen_next,
                target=target_name,
                source="migration",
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

    t_re1 = stage(client, "\n业务规则。\n说明一。\n", "proj_dw", "re1.md")
    v_re1 = confirm(client, client.app.state.settings, t_re1)["version_id"]
    frozen_r = freeze_sources(**publish(client, "proj_dw"))
    with factory.begin() as db:
        rr1 = create(
            db, user_id=user, task_id="re_1", frozen=frozen_r, target="新规则", source="migration"
        )
        rr1.phase = "merged"
        ver = db.get(ZoneADocumentVersion, v_re1)
        rule1 = Rule(
            target="新规则",
            business_domain="统计",
            object="订单",
            applicable_scope="全部",
            effective_from=None,
            effective_to=None,
            statement_type="definition",
            assertion="说明一。",
            formula=None,
            conditions=[],
            exceptions=[],
            grain="不适用",
            unit="不适用",
            precision="不适用",
        )
        anchor1 = dict(
            project_id="proj_dw",
            doc_id=ver.doc_id,
            version_id=v_re1,
            parser_version=ver.parser_version,
            section_id=json.loads(ver.lines_json)[2]["section_id"],
            start_line=3,
            end_line=3,
        )
        key1 = semantic_fingerprint(rule1)
        db.add(
            Evidence(
                run_id=rr1.run_id,
                fingerprint=evidence_fingerprint(anchor1, "说明一。"),
                status="MERGED",
                required=True,
                anchor=anchor1,
                mentions=[dict(mention_id=key1)],
                reason="核实",
                rules=[
                    dict(
                        fingerprint=key1,
                        mention_ids=[key1],
                        rule=rule1.model_dump(),
                        destination="rule",
                        status="MERGED",
                        reason="核实",
                    )
                ],
            )
        )
        materialize(db, rr1, settings=client.app.state.settings, user_id=user)
        p_re1 = rr1.proposal_id
    rev_r1 = data(client.get(f"{REVIEW}/items/{p_re1}"))
    edited_r1 = data(
        client.patch(
            f"{REVIEW}/items/{p_re1}/draft",
            json=dict(
                expected_revision=rev_r1["current_revision"],
                evidence_refs=["manual:cycle@v1"],
            ),
        )
    )
    commit(client, edited_r1)
    frozen_r = freeze_sources(**publish(client, "proj_dw"))

    t_re2 = stage(client, "\n业务规则。\n说明二。\n", "proj_dw", "re2.md")
    v_re2 = confirm(client, client.app.state.settings, t_re2)["version_id"]
    frozen_r = freeze_sources(**publish(client, "proj_dw"))
    with factory.begin() as db:
        rr2 = create(
            db, user_id=user, task_id="re_2", frozen=frozen_r, target="新规则二", source="migration"
        )
        rr2.phase = "merged"
        ver2 = db.get(ZoneADocumentVersion, v_re2)
        rule2 = Rule(
            target="新规则二",
            business_domain="统计",
            object="订单",
            applicable_scope="全部",
            effective_from=None,
            effective_to=None,
            statement_type="definition",
            assertion="说明二。",
            formula=None,
            conditions=[],
            exceptions=[],
            grain="不适用",
            unit="不适用",
            precision="不适用",
        )
        anchor2 = dict(
            project_id="proj_dw",
            doc_id=ver2.doc_id,
            version_id=v_re2,
            parser_version=ver2.parser_version,
            section_id=json.loads(ver2.lines_json)[2]["section_id"],
            start_line=3,
            end_line=3,
        )
        key2 = semantic_fingerprint(rule2)
        db.add(
            Evidence(
                run_id=rr2.run_id,
                fingerprint=evidence_fingerprint(anchor2, "说明二。"),
                status="MERGED",
                required=True,
                anchor=anchor2,
                mentions=[dict(mention_id=key2)],
                reason="核实",
                rules=[
                    dict(
                        fingerprint=key2,
                        mention_ids=[key2],
                        rule=rule2.model_dump(),
                        destination="rule",
                        status="MERGED",
                        reason="核实",
                    )
                ],
            )
        )
        materialize(db, rr2, settings=client.app.state.settings, user_id=user)
        p_re2 = rr2.proposal_id
    rev_r2 = data(client.get(f"{REVIEW}/items/{p_re2}"))
    edited_r2 = data(
        client.patch(
            f"{REVIEW}/items/{p_re2}/draft",
            json=dict(
                expected_revision=rev_r2["current_revision"],
                evidence_refs=[],
            ),
        )
    )
    commit(client, edited_r2)
    frozen_r = freeze_sources(**publish(client, "proj_dw"))

    t_re3 = stage(client, "\n业务规则。\n说明三。\n", "proj_dw", "re3.md")
    v_re3 = confirm(client, client.app.state.settings, t_re3)["version_id"]
    frozen_r = freeze_sources(**publish(client, "proj_dw"))
    with factory.begin() as db:
        rr3 = create(
            db, user_id=user, task_id="re_3", frozen=frozen_r, target="新规则三", source="migration"
        )
        rr3.phase = "merged"
        ver3 = db.get(ZoneADocumentVersion, v_re3)
        rule3 = Rule(
            target="新规则三",
            business_domain="统计",
            object="订单",
            applicable_scope="全部",
            effective_from=None,
            effective_to=None,
            statement_type="definition",
            assertion="说明三。",
            formula=None,
            conditions=[],
            exceptions=[],
            grain="不适用",
            unit="不适用",
            precision="不适用",
        )
        anchor3 = dict(
            project_id="proj_dw",
            doc_id=ver3.doc_id,
            version_id=v_re3,
            parser_version=ver3.parser_version,
            section_id=json.loads(ver3.lines_json)[2]["section_id"],
            start_line=3,
            end_line=3,
        )
        key3 = semantic_fingerprint(rule3)
        db.add(
            Evidence(
                run_id=rr3.run_id,
                fingerprint=evidence_fingerprint(anchor3, "说明三。"),
                status="MERGED",
                required=True,
                anchor=anchor3,
                mentions=[dict(mention_id=key3)],
                reason="核实",
                rules=[
                    dict(
                        fingerprint=key3,
                        mention_ids=[key3],
                        rule=rule3.model_dump(),
                        destination="rule",
                        status="MERGED",
                        reason="核实",
                    )
                ],
            )
        )
        materialize(db, rr3, settings=client.app.state.settings, user_id=user)
        p_re3 = rr3.proposal_id
    rev_r3 = data(client.get(f"{REVIEW}/items/{p_re3}"))
    edited_r3 = data(
        client.patch(
            f"{REVIEW}/items/{p_re3}/draft",
            json=dict(
                expected_revision=rev_r3["current_revision"],
                evidence_refs=["manual:cycle@v1"],
            ),
        )
    )
    commit(client, edited_r3)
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
