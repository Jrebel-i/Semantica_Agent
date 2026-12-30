"""A 区迁移交接 §8。模型和 DTB 使用本地响应，审批、发布和 MCP 走应用入口。"""

import json
import re
import secrets
from copy import deepcopy
from datetime import UTC, datetime, timedelta

import pytest
import test_cross_doc_migration as cross
import test_distillation_auto_approval as auto
import test_migration_candidate_evidence as candidates
import test_migration_mappings as mapping
import test_sql_variant_integration as sql
import test_synthesis_review as review
import yaml
from native_adp_helpers import MAPPING, MODEL, REVIEW, build_release, data, prepare
from sqlalchemy import event, select
from sqlalchemy.orm import Session
from test_cross_doc_migration import sources as sources
from test_cross_doc_migration import warehouse as warehouse
from test_document_snapshots import confirm
from test_document_snapshots import kb as kb
from test_migration_topic_routing import statement
from test_native_knowledge_topics import commit, decide
from test_project_mcp import account, call, initialize
from test_query_sample import KEY
from test_single_asset_topic_read import set_archive_policy, text
from test_stage1_semantic_v2 import Gateway as Extraction
from test_stage2_semantic_v2 import Gateway, _physical_evidence, _set_obligation
from test_wave_g_metric_degradation import assert_pending, planned
from test_zone_b_publication import BASE, pull

from semantica_agent.modules.builds.models import Build
from semantica_agent.modules.distillation.evidence_ledger import Run
from semantica_agent.modules.distillation.native_plan import NativePlan, PlanBlocker
from semantica_agent.modules.distillation.semantic_pipeline import analyze
from semantica_agent.modules.distillation.synthesis_records import BatchRecord
from semantica_agent.modules.documents.models import ZoneAMigrationCall, ZoneAMigrationTask
from semantica_agent.modules.jobs.usecases import claim_job, run_claimed_job
from semantica_agent.modules.operations.models import PlatformModelConfig
from semantica_agent.modules.semantics.topics import parse_topic
from semantica_agent.modules.warehouse.models import DtbPullBatch
from semantica_agent.modules.warehouse.scheduler import run_due_pulls
from semantica_agent.modules.warehouse.snapshot_store import deliver_pending
from semantica_agent.modules.warehouse.usecases import reconcile_delivered_batches

SCOPE = "核对全量时允许取消分类限制"
ROWS = [
    f"| Category = 'A' | 业务默认筛选，可取消，{SCOPE} |",
    "| Amount > 10 | 业务筛选(不固定)，初次抽查，赠品除外 |",
    "| Amount > 20 | 业务筛选(不固定)，复核高一档样本 |",
]


def test_m01_same_label_two_thresholds_and_missing_value_blocker(warehouse, sources):
    _, topic, _, metric = _trade(warehouse, rows=sql.CRV_ROWS[1:3])
    (link,) = metric["nonportable_extensions"][0]["data"]["knowledge_refs"]
    assert link["ref"] == topic["structured_doc"]["ref"]
    with warehouse[2]() as db:
        (route,) = db.scalars(select(sql.Evidence)).one().rules
        facts = route["delivered_facts"]
    assert len(facts) == 2
    for i, threshold in enumerate((10, 20)):
        fact = facts[i]
        assert fact["predicate"] == f"Amount > {threshold}" and fact["kind"] == "exploratory"
        assert fact["operator"] == ">" and fact["values"] == [str(threshold)]
        assert fact["knowledge_ref"] == link["ref"]
        paragraph = topic["yaml_content"].split("\n\n")[i + 1]
        assert f"amount严格大于 {threshold}（不包含等于 {threshold}）" in paragraph
        assert "可选" in paragraph
    blocked, claim = sql._filter_plan(sql.CRV_ROWS[1] + "\n| — | 业务筛选(不固定) |")
    assert not blocked.docs and claim.blocker_code == "FILTER_CONDITION_MISSING"
    assert "第 9 行" in claim.reason and "未找到对应的筛选对象和取值" in claim.reason


def test_m02_default_mandatory_optional_and_example_coexist():
    fixed, optional, _, example = sql.CRV_ROWS
    plan, claim = sql._filter_plan("\n".join([fixed, "| EventID > 0 | 强制 |", optional, example]))
    assert plan.assets[claim.ref].payload["required_filters"] == ["category = 'A'", "eventid > 0"]
    assert [f.kind for f in claim.delivered_facts] == [
        "default_freq",
        "required",
        "exploratory",
        "example",
    ]
    for label in ("默认筛选", "历史频次 90%"):
        blocked, claim = sql._filter_plan(f"| Category = 'A' | {label} |")
        assert not blocked.docs and claim.blocker_code == "FILTER_MANDATORY_UNPROVEN"
        assert "补充确认" in claim.reason


def _trade(warehouse, *, rows=ROWS):
    document = (
        sql.SINGLE_TABLE + "## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n" + "\n".join(rows)
    )
    frozen, user, version = sql.setup_release(warehouse, document, "SUM(Amount)")
    with warehouse[2].begin() as db:
        run = sql._new_run(db, user, "trade", frozen, target="交易额")
        run.phase = "merged"
        sql.add_document(db, run, version, "SUM(Amount)")
        sql.materialize(db, run, settings=warehouse[0].app.state.settings, user_id=user)
        assert run.proposal_id, run.blocker
        pid = run.proposal_id
    item = data(warehouse[0].get(f"{REVIEW}/items/{pid}"))
    (topic,) = [f for f in item["files"] if f["layer"] == "knowledge"]
    (model,) = [f["structured_doc"] for f in item["files"] if f["layer"] == "semantic"]
    (dataset,) = model["datasets"]
    (metric,) = dataset["metrics"]
    return item, topic, dataset, metric


def _reject(warehouse, item, change):
    client = warehouse[0]
    evidence = item["impact_summary"]["topic_evidence"]
    edits, bindings = [], []
    for file in item["files"]:
        path = file["file_path"]
        edit = dict(file_path=path, operation=file["operation"])
        edits.append(edit)
        if file["layer"] != "knowledge":
            edit["structured_doc"] = file["structured_doc"]
            continue
        body = file["yaml_content"]
        parts = body.strip().split("\n\n")
        indices = list(range(len(evidence)))
        if change in ("drop_exception", "drop_boundary"):
            position = 1 if change == "drop_exception" else 2
            del parts[position + 1], indices[position]
        elif change == "label":
            parts[2] = "业务筛选(不固定)"
        elif change == "threshold":
            parts[3] = parts[3].replace("20", "30")
        elif change == "source":
            indices[1], indices[2] = indices[2], indices[1]
        elif change == "wrong_topic":
            path = path.rsplit("/", 1)[0] + "/other.md"
            edit["file_path"] = path
            parts[0] = "# 其他指标"
        body = edit["yaml_content"] = "\n\n".join(parts) + "\n"
        doc = parse_topic(path, body)
        for section, index in zip(doc["sections"], indices, strict=True):
            (span,) = evidence[index]["source_evidence_refs"]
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
            url + "/draft", json=dict(expected_revision=1, files=edits, topic_bindings=bindings)
        )
    )
    assert revised["current_revision"] == 2
    saved_paths = {f["file_path"]: f["yaml_content"] for f in revised["files"]}
    edited_topic = next(e for e in edits if "yaml_content" in e)
    assert saved_paths[edited_topic["file_path"]] == edited_topic["yaml_content"]
    response = decide(client, revised)
    assert response.status_code == 409 and response.json()["code"] == "SYNTHESIS_UNRESOLVED", (
        response.status_code,
        response.json().get("code"),
    )
    saved = data(client.get(url))
    assert not saved["decisions"] and not saved["commit_job_id"] and not saved["commit_status"]
    with warehouse[2]() as db:
        assert not db.scalar(select(auto.ZoneCCommitRun).filter_by(proposal_id=item["proposal_id"]))
        assert not db.scalar(select(auto.BackgroundJob).filter_by(kind="zone_c_commit"))


@pytest.mark.parametrize("change", ["drop_exception", "label"])
def test_m03_short_exception_preserved_and_label_only_blocked(warehouse, sources, change):
    blocked, claim = sql._filter_plan(ROWS[1] + "\n|  | 业务筛选(不固定) |")
    assert not blocked.docs and claim.blocker_code == "FILTER_CONDITION_MISSING"
    assert "第 9 行" in claim.reason
    item, topic, _, _ = _trade(warehouse)
    paragraphs = topic["yaml_content"].strip().split("\n\n")[1:]
    assert len(paragraphs) == 3 and "赠品除外" in paragraphs[1]
    assert "业务筛选(不固定)" not in paragraphs
    proof = item["impact_summary"]["topic_evidence"][1]
    assert proof["section_anchor"] == "p2"
    (span,) = proof["source_evidence_refs"]
    with warehouse[2]() as db:
        lines = db.get(sql.ZoneADocumentVersion, span["version_id"]).normalized_text.splitlines()
    assert lines[span["start_line"] - 1] == ROWS[1]
    _reject(warehouse, item, change)


@pytest.mark.parametrize("change", ["valid_control", "wrong_topic", "drop_boundary", "threshold"])
def test_m04_linked_topic_answers_boundary_and_tamper_returns_409(warehouse, sources, change):
    item, topic, dataset, metric = _trade(warehouse)
    assert metric["display_name"] == "交易额" and metric["expression"]["sql"] == "SUM(amount)"
    assert any(
        f["name"] == "amount" and f["expression"]["sql"] == "Amount" for f in dataset["fields"]
    )
    ext = metric["nonportable_extensions"][0]["data"]
    assert not ext.get("required_filters")
    (link,) = ext["knowledge_refs"]
    assert link["ref"] == topic["structured_doc"]["ref"]
    body = topic["yaml_content"]
    assert "Category等于「A」" in body and SCOPE in body
    for value, purpose in [(10, "初次抽查"), (20, "复核高一档样本")]:
        assert any(
            f"严格大于 {value}（不包含等于 {value}）" in p and purpose in p
            for p in body.split("\n\n")
        )
    if change == "valid_control":
        edits = [
            dict(
                file_path=f["file_path"],
                operation=f["operation"],
                **(
                    {"yaml_content": f["yaml_content"]}
                    if f["layer"] == "knowledge"
                    else {"structured_doc": f["structured_doc"]}
                ),
            )
            for f in item["files"]
        ]
        bindings = [
            dict(
                knowledge_ref=e["knowledge_ref"],
                section_anchor=e["section_anchor"],
                content_sha256=e["content_sha256"],
                source_evidence_refs=[
                    {k: s[k] for k in ("doc_id", "version_id", "start_line", "end_line")}
                    for s in e["source_evidence_refs"]
                ],
            )
            for e in item["impact_summary"]["topic_evidence"]
        ]
        url = f"{REVIEW}/items/{item['proposal_id']}"
        revised = data(
            warehouse[0].patch(
                url + "/draft", json=dict(expected_revision=1, files=edits, topic_bindings=bindings)
            )
        )
        assert revised["current_revision"] == 2
        approved = decide(warehouse[0], revised)
        assert approved.status_code == 200 and approved.json()["data"]["status"] == "approved"
        return
    if change == "wrong_topic":
        link["ref"] = link["ref"].split("__")[0] + "__other"
    _reject(warehouse, item, change)


def _receipts(factory):
    with factory() as db:
        tasks = list(db.scalars(select(ZoneAMigrationTask)))
        assert tasks
        for task in tasks:
            audit = json.loads(task.verification_payload_json)["semantic_audit"]
            assert audit["protocol"] == "stage1-semantic-v3"
            assert set(audit["verifier_verdicts"]) == {"verifier_1", "verifier_2"}
            assert audit["quorum_required"] == 2 and all(audit["verifier_verdicts"].values())
            calls = db.scalars(select(ZoneAMigrationCall).filter_by(task_id=task.task_id))
            assert len({c.model_name for c in calls}) == 3
        runs = list(db.scalars(select(Run)))
        assert runs
        for run in runs:
            assert len({entry["model"] for entry in run.config["models"]}) == 3
            assert run.config["protocol"] == "verify-v3" and run.config["rules"] == "semantic-v15"
            assert run.config["behavior_revision"] == "stage2-ossie-v1"
            records = list(
                db.scalars(select(BatchRecord).filter_by(run_id=run.run_id, state="verified"))
            )
            for record in records:
                if record.stage in {"audit_1", "audit_2"}:
                    votes = record.result["verdicts"]
                    assert votes and all(
                        v["verdict"] == "PASS" and v["dispositions"] for v in votes
                    )
            assert {"audit_1", "audit_2", "inv_1", "inv_2"} <= {
                r.stage for r in records if r.result and r.request_ids
            }


def test_m05_empty_zone_c_first_mapping_and_dual_verified_auto_approval(warehouse, sources):
    item, doc, dataset = mapping.physical_proposal(warehouse, automatic=True)
    _receipts(warehouse[2])
    assert len(item["files"]) == 3 and all(f["operation"] == "create" for f in item["files"])
    assert "订单终端" in next(f["yaml_content"] for f in item["files"] if f["layer"] == "ontology")
    assert {f["name"] for f in dataset["fields"]} == {"client_os", "order_no"}
    (binding,) = doc["nonportable_extensions"][0]["data"]["bindings"]
    assert doc["concept_mappings"][0]["object_mappings"] == [{"expression": binding["fields"][0]}]
    assert (
        item["status"] == "approved" and item["commit_job_id"] and item["commit_status"] == "queued"
    )
    assert [d["action"] for d in item["decisions"]] == ["approve"]


def test_m06_existing_logical_field_preserves_qualified_name_and_alias():
    docs = mapping.documents()
    del docs[MAPPING]
    baseline = deepcopy(docs[MODEL])
    claim = mapping.definition()
    plan = mapping.plan_for(claim, docs, source="订单终端对应逻辑字段 orders.os_type。")
    plan.build()
    assert mapping.binding(plan, claim)["fields"] == ["orders.os_type"]
    assert plan.docs[MODEL] == baseline
    assert any(
        f["name"] == "os_type" and f["expression"]["sql"] == "client_os"
        for f in baseline["datasets"][0]["fields"]
    )


def test_m07_same_table_shared_mapping_and_cross_model_ambiguity():
    first = mapping.definition(mapping.CANDIDATE)
    second = mapping.definition(
        dict(mapping.CANDIDATE, proposed_column="paid_cny"),
        target="订单实付",
        text="订单实付指订单支付的金额。",
    )
    plan = mapping.plan_for(first)
    plan.claims.append(second)
    plan.build()
    (model,) = [d for p, d in plan.docs.items() if p.startswith("semantic_models/")]
    (dataset,) = model["datasets"]
    for claim, column in [(first, "client_os"), (second, "paid_cny")]:
        assert mapping.binding(plan, claim)["fields"] == [dataset["name"] + "." + column]
    docs = mapping.documents()
    del docs[MAPPING]
    duplicate = deepcopy(docs[MODEL])
    duplicate["name"] = "other"
    duplicate["datasets"][0]["metrics"] = []
    docs["semantic_models/other.semantic_model.yaml"] = duplicate
    ambiguous = mapping.plan_for(
        mapping.definition(), docs, source="订单终端对应逻辑字段 orders.os_type。"
    )
    with pytest.raises(PlanBlocker) as error:
        ambiguous.build()
    assert error.value.code == "MAPPING_AMBIGUOUS" and ambiguous.docs == ambiguous.before
    qualified = mapping.definition()
    plan = mapping.plan_for(
        qualified, docs, source="订单终端对应逻辑字段 air_order.orders.os_type。"
    )
    plan.build()
    assert mapping.binding(plan, qualified)["fields"] == ["orders.os_type"]
    (mapping_doc,) = [d for p, d in plan.docs.items() if p.startswith("mappings/")]
    assert mapping_doc["semantic_model_ref"]["name"] == "air_order"


def test_m08_physical_defects_blocked_even_when_both_verifiers_pass(warehouse, sources):
    run = mapping.physical_proposal(warehouse, automatic=True, column="absent_os")
    _receipts(warehouse[2])
    assert run["phase"] == "blocked" and run["blocker_code"] == "MAPPING_UNPROVEN"
    assert not run["proposal_id"] and "absent_os" not in run["blocker"]
    assert "supplement" in run["available_actions"]
    other = dict(candidates.CANDIDATE, start_offset=2, end_offset=8)
    assert candidates.read([other]) == candidates.MENTION
    # A verified definition must not inherit another declaration on the same line.
    original = mapping.definition()
    clause = original.statement.assertion
    docs = mapping.documents()
    del docs[MAPPING]
    separate = mapping.plan_for(
        original, docs, source=clause + "其他场景中，订单终端对应逻辑字段 orders.os_type。"
    )
    original.sources[0].anchor.update(start_offset=0, end_offset=len(clause))
    separate.build()
    assert not original.mapping_refs and not any(
        path.startswith("mappings/") for path in separate.docs
    )
    denied = deepcopy(candidates.MANIFEST)
    denied["graph"][0]["payload"]["query_policy"] = "denied"
    result = candidates.read([candidates.CANDIDATE], manifest=denied)
    assert result["physical_candidates"] == [{"physical_mapping_blocked": True}]
    assert candidates.TABLE not in str(result)
    for candidate in (
        result["physical_candidates"][0],
        dict(mapping.CANDIDATE, proposed_column="paid_cny"),
    ):
        claim = mapping.definition(candidate)
        plan = mapping.plan_for(
            claim, mapping.documents(), source="订单终端对应逻辑字段 orders.os_type。"
        )
        with pytest.raises(PlanBlocker) as error:
            plan.build()
        assert error.value.code == "MAPPING_UNPROVEN" and not claim.mapping_refs
        assert plan.docs == plan.before
        err_text = str(error.value)
        assert (
            candidates.TABLE not in err_text
            and mapping.TABLE not in err_text
            and "paid_cny" not in err_text
        )


def test_m09_adp_three_docs_process_scenarios_gmv_settlement(warehouse, sources):
    client = warehouse[0]
    prepare(warehouse)
    docs = {
        "ADP 流程": [
            ("ADP 流程", "process", "出票后按订单结算。"),
            ("ADP", "scenario", "ADP 查看 GMV。"),
            ("大盘", "scenario", "大盘查看 GMV。"),
        ],
        "指标字典": [("GMV", "formula", "GMV=订单成交金额。")],
        "结算政策": [("结算订单", "definition", "结算订单指已支付订单，退款排除。")],
    }
    expected = set()
    for name, rows in docs.items():
        version = cross.upload(client, name, rows)
        expected.update(
            (version["doc_id"], version["version_id"], i, i) for i in range(2, len(rows) + 2)
        )
    build_release(client)
    runs = cross.migrate(client, "adp")
    assert len(runs) == 5 and all(r["phase"] == "merged" for r in runs)
    (pid,) = {r["proposal_id"] for r in runs}
    draft = data(client.get(f"{REVIEW}/items/{pid}"))
    (topic,) = [f for f in draft["files"] if f["layer"] == "knowledge"]
    assert topic["yaml_content"].strip() == "# ADP 流程\n\n出票后按订单结算。"
    (root,) = [
        f["structured_doc"]["annotations"]["semantica"]
        for f in draft["files"]
        if f["layer"] == "ontology"
    ]
    (gmv,) = root["pending_metrics"]
    assert gmv["display_name"] == "GMV" and not gmv.get("knowledge_refs")
    scenarios = {s["display_name"]: s for s in root["scenarios"]}
    assert set(scenarios) == {"ADP", "大盘"}
    assert all(s["metric_groups"][0]["metrics"] == [gmv["ref"]] for s in scenarios.values())
    assert scenarios["ADP"]["knowledge_refs"] == [
        dict(ref=topic["structured_doc"]["ref"], purpose="background")
    ]
    assert not scenarios["大盘"].get("knowledge_refs")
    assert root["rules"][0]["exceptions"] == ["退款排除"]
    assert {
        (a["doc_id"], a["version_id"], a["start_line"], a["end_line"])
        for a in draft["evidence_items"]
    } == expected


def test_m10_multi_process_same_domain_seven_duplicates_and_rerun_idempotence(warehouse, sources):
    claims = []
    scopes = ("机票订单", "退改订单")
    for scope in scopes:
        claims.append(statement("订单终端", f"{scope}使用的设备。", 1, scope=scope))
        claims.extend(
            statement("订单终端流程", f"{scope}办理第{i}步。", i, scope=scope, process=True)
            for i in (3, 2)
        )
    plan = NativePlan({}, claims, True)
    plan.build()
    assert {d["markdown"] for p, d in plan.docs.items() if p.endswith(".md")} == {
        f"# 订单终端流程\n\n{s}办理第2步。\n\n{s}办理第3步。\n" for s in scopes
    }
    client = warehouse[0]
    prepare(warehouse)
    line = "订单支付后进入结算。"
    versions = [cross.upload(client, f"流程{i}", [("支付", "process", line)]) for i in range(7)]
    build_release(client)
    state = client.app.state
    budgets = state.settings.platform_model_budgets
    original_budgets = budgets.copy()
    for name, budget in list(budgets.items()):
        budgets[name] = budget.model_copy(update={"output": 1350})
    (run,) = cross.migrate(client, "seven")
    path = f"{REVIEW}/synthesis-runs/{run['synthesis_run_id']}"

    class Invalid:
        def complete(self, **kwargs):
            return {}

    for key, model in [("interrupted", Invalid()), ("retry", cross.MapClient())]:
        assert (
            run["phase"] == "blocked"
            and run["coverage"]["verified"] == 6
            and not run["proposal_id"]
        )
        queued = data(
            client.post(
                path + "/resume", json=dict(expected_version=run["version"], idempotency_key=key)
            )
        )
        done = analyze(
            state.engine,
            state.settings,
            run["synthesis_run_id"],
            client=model,
            job=claim_job(state.engine, queued["job_id"]),
        )
        cross.finish_migration(client, done)
        run = data(client.get(path))
    assert run["phase"] == "merged" and run["coverage"]["routed_statements"] == 7
    draft = data(client.get(f"{REVIEW}/items/{run['proposal_id']}"))
    (file,) = draft["files"]
    assert file["yaml_content"].strip() == "# 支付\n\n" + line
    (section,) = draft["impact_summary"]["topic_evidence"]
    spans = section["source_evidence_refs"]
    assert len(spans) == 7 and {
        (s["doc_id"], s["version_id"], s["start_line"], s["end_line"]) for s in spans
    } == {(v["doc_id"], v["version_id"], 2, 2) for v in versions}

    budgets.update(original_budgets)
    (rerun,) = cross.migrate(client, "seven-again")
    assert rerun["proposal_id"] == run["proposal_id"]
    after = data(client.get(f"{REVIEW}/items/{rerun['proposal_id']}"))
    assert after["files"] == draft["files"]
    assert after["impact_summary"]["topic_evidence"] == [section]
    with warehouse[2]() as db:
        assert db.scalars(select(auto.DistillationProposal)).one().proposal_id == run["proposal_id"]


def test_m11_unbound_metric_no_sql_and_conditional_explanation_topic():
    for kwargs, reason in [
        ({"document": ""}, "物理绑定"),
        ({"precision": "0.01"}, "计算精度"),
        (
            {
                "exceptions": ["赠品除外"],
                "document": "合计\nSUM(Amount)，赠品除外。\n" + sql.SINGLE_TABLE,
            },
            "业务例外",
        ),
    ]:
        plan, claim = planned(**kwargs)
        assert_pending(plan, claim)
        payload = plan.assets[claim.ref].payload
        assert reason in payload["pending_reason"] and "求和" in payload["business_formula"]
        if "exceptions" not in kwargs:
            assert not any(p.endswith(".md") for p in plan.docs)
            continue
        (binding,) = plan.bindings
        assert binding.knowledge_ref == payload["knowledge_refs"][0]["ref"]
        topic = plan.assets[binding.knowledge_ref].payload
        assert topic["markdown"].strip() == "# 合计\n\n业务例外为赠品除外。"
        assert payload["pending_reason"] not in topic["markdown"]
        assert binding.section_anchor == topic["sections"][0]["section_anchor"]
        (source,) = binding.source_evidence_refs
        assert (source.doc_id, source.version_id, source.start_line) == ("a", "v1", 2)


@pytest.mark.parametrize("change", ["column", "condition", "unlink", "source"])
def test_m12_post_edit_tampering_blocked_with_409(warehouse, sources, change):
    item, _, dataset, metric = _trade(warehouse)
    ext = metric["nonportable_extensions"][0]["data"]
    if change == "column":
        next(f for f in dataset["fields"] if f["name"] == "amount")["expression"]["sql"] = "EventID"
    elif change == "condition":
        ext["required_filters"] = ["amount > 10"]
    elif change == "unlink":
        del ext["knowledge_refs"]
    _reject(warehouse, item, change)


@pytest.mark.parametrize(
    "problem", ["missing", "duplicate", "s04_vote", "s16_vote", "supplement", "conflict", "gateway"]
)
def test_m13_missing_duplicate_models_dropped_vote_supplement_conflict_gateway_error(kb, problem):
    from test_stage2_semantic_v2 import setup as conflict_setup

    client, settings = kb
    if problem == "conflict":
        engine, _, run = conflict_setup(kb, 2, tails=["含税", "不含税"])
    else:
        engine, _, run = auto.setup(kb)
    url = review.ROOT + run.run_id
    settings.distillation_require_manual_approval = problem in (
        "missing",
        "duplicate",
        "s04_vote",
        "s16_vote",
    )

    class Failure:
        def complete(self, **kwargs):
            raise TimeoutError

    if problem == "supplement":
        with Session(engine) as db, db.begin():
            review.set_run_blocker(
                db.get(Run, run.run_id), kind="evidence", code="EVIDENCE_MISSING", message="待补证"
            )
        pending = data(client.get(url))
        assert pending["review_kind"] == "evidence" and "supplement" in pending["available_actions"]
        reason = "核对出票范围-8237"
        queued = data(
            review.post(
                client, run, "review", dict(review.command(), decision="supplement", reason=reason)
            )
        )
        job = claim_job(engine, queued["job_id"])
    else:
        job = auto.dispatch(client, run, "acceptance")
    model = (
        Failure()
        if problem == "gateway"
        else Gateway("CONTRADICTORY" if problem == "conflict" else "EQUIVALENT")
    )
    result = analyze(engine, settings, run.run_id, client=model, job=job)
    current = data(client.get(url))
    if problem in ("conflict", "gateway"):
        assert not current["proposal_id"] and current["phase"] == "blocked"
        if problem == "gateway":
            assert current["blocker_kind"] == "technical" and not current["review_kind"]
            assert set(current["available_actions"]) == {"resume", "reanalyze", "cancel"}
            assert (
                review.post(
                    client,
                    run,
                    "review",
                    dict(review.command(result.version), decision="keep", reason="沿用"),
                ).status_code
                == 409
            )
        else:
            assert (
                current["review_kind"] == "conflict"
                and "supplement" in current["available_actions"]
            )
            body = dict(
                review.command(result.version), decision="keep", reason="等待财务确认含税范围"
            )
            data(review.post(client, run, "review", body))
            refreshed = data(client.get(url))
            assert (
                refreshed["phase"] == "kept"
                and refreshed["review_history"][0]["reason"] == body["reason"]
            )
        return
    if problem in ("missing", "duplicate"):
        from semantica_agent.modules.operations.model_policy import resolve_model_policy

        with Session(engine) as db, db.begin():
            config = db.get(PlatformModelConfig, "default")
            config.secondary_verify_model = (
                "" if problem == "missing" else config.default_verify_model
            )
        for stage2 in (False, True):
            with pytest.raises(sql.AppError) as rejected:
                resolve_model_policy(engine, settings, stage2=stage2)
            assert rejected.value.code == "MODEL_POLICY_INVALID"
    pid = result.proposal_id
    assert pid and result.phase == "merged"
    if problem == "supplement":
        blind = [(m, p) for m, k, p in model.calls if k == "InventoryWireV3"]
        assert (
            len({m for m, _ in blind}) == 2
            and reason not in str(blind)
            and "review_hint" not in str(blind)
        )
        assert [p["review_hint"] for _, k, p in model.calls if k == "Stage2ExtractWireV3"] == [
            reason
        ]
        assert current["review_history"][0]["reason"] == reason
    else:
        with Session(engine) as db, db.begin():
            live = db.get(Run, run.run_id)
            if problem in ("missing", "duplicate"):
                models = live.config["models"][:2]
                if problem == "duplicate":
                    models.append(models[-1])
                live.config = dict(live.config, models=models)
            elif problem == "s04_vote":
                db.delete(
                    db.scalars(
                        select(ZoneAMigrationCall)
                        .filter_by(role="verifier_2")
                        .where(ZoneAMigrationCall.stage.startswith("audit"))
                    ).one()
                )
            else:
                db.delete(
                    db.scalars(
                        select(BatchRecord).filter_by(stage="audit_2", state="verified")
                    ).one()
                )
            db.flush()
            settings.distillation_require_manual_approval = False
            assert not auto._maybe_auto_approve_in_session(
                db,
                project=db.get(auto.Project, run.project_id),
                actor=auto.resolve_job_actor(db, user_id=run.user_id, job_id=run.run_id),
                proposal_id=pid,
                request_id=run.run_id,
                settings=settings,
                ts=auto._utc_now(),
            )
    draft = data(client.get(f"{auto.QUEUE}/items/{pid}"))
    assert (
        draft["status"] == "pending_review"
        and not draft["commit_job_id"]
        and not draft["decisions"]
    )


BOUNDARY = "常规报表默认查看A类交易，核对全量时允许取消分类限制"
FILTERS = [
    ("category = 'A'", BOUNDARY),
    ("paid_cny > 10", "初次抽查可选金额门槛（元）"),
    ("paid_cny > 20", "复核时可选金额门槛（元）"),
]
FORMULA = "SUM(paid_cny)"
TERMINAL = mapping.definition().statement
TRADE = mapping.definition(
    text="按订单实付金额汇总", target="交易额", statement_type="formula", formula=FORMULA, unit="元"
).statement


class _WarehouseGateway(Gateway):
    def respond(self, **kwargs):
        answer = super().respond(**kwargs)
        target = json.loads(json.loads(kwargs["request"])["messages"][1]["content"])["target"]
        rule = {TERMINAL.target: TERMINAL, TRADE.target: TRADE}[target]
        if "inventories" in answer:
            return _set_obligation(
                answer, kwargs["request"], "DEFINITION", "NEUTRAL", rule.assertion
            )
        if "core_definitions" in answer:
            (claim,) = answer["core_definitions"]
            claim["rule"] = rule.model_dump()
            if rule == TRADE:
                answer["formulas_and_grains"].append(answer["core_definitions"].pop())
                answer["physical_evidence"] = [
                    _physical_evidence(
                        claim["id"],
                        formula=FORMULA,
                        span=FORMULA,
                        source_tables=[mapping.TABLE],
                        grain_columns=["order_no"],
                        filters=[
                            dict(kind="EXPLORATORY", expression=expr, source_span=expr)
                            for expr, _ in FILTERS
                        ],
                    )
                ]
        return answer


def _warehouse_proposal(warehouse):
    client, gateway, factory, _ = warehouse
    state = client.app.state
    settings = state.settings
    # One dropped column out of seven stays within the default 15% publication limit.
    columns = ("order_no", "client_os", "category", "city", "status", "currency", "paid_cny")
    gateway.tables_rows = [
        dict(
            gateway.tables_rows[0],
            table_name="eligible_orders",
            column_name=name,
            seq_no=i,
            grain=["order_no"],
            data_type="BIGINT" if name == "paid_cny" else "STRING",
        )
        for i, name in enumerate(columns, 1)
    ]
    data(
        client.put(
            BASE + "/config",
            json=dict(
                enabled=True,
                cron_expr="0 2 * * *",
                timezone="UTC",
                catalog_whitelist=["hive"],
                auto_deliver_and_publish=True,
            ),
        )
    )
    assert pull(client)["snapshot_status"] == "imported"
    settings.stage1_verification_protocol = settings.stage2_verification_protocol = "semantic_v2"
    settings.distillation_require_manual_approval = True
    with factory.begin() as db:
        cfg = db.get(PlatformModelConfig, "default")
        cfg.secondary_verify_model = "second"
        settings.platform_model_budgets["second"] = settings.platform_model_budgets[
            cfg.default_verify_model
        ]

    class Extract(Extraction):
        def extract(self, spans, stage):
            result = super().extract(spans, stage)
            for candidate in result["candidates"]:
                candidate.update(
                    term=TERMINAL.target, summary=TERMINAL.assertion, **mapping.CANDIDATE
                )
            return result

    for rule, detail in [
        (TERMINAL, "字段 client_os。"),
        (TRADE, f"粒度 order_no，交易额={FORMULA}"),
    ]:
        gateway = state.zone_a_migration_client = Extract()
        gateway.mode = "mapping" if rule == TERMINAL else ""
        gateway.changes = dict(
            normalized_term=rule.target,
            business_domain=rule.business_domain,
            applicable_scope=rule.applicable_scope,
            statement_type=rule.statement_type,
        )
        body = f"{rule.assertion}来源表 {mapping.TABLE}，{detail}"
        if rule == TRADE:
            body += "".join(f"\n| {expr} | {note} |" for expr, note in FILTERS)
        upload = data(
            client.post(
                cross.ZONE + "/documents",
                files=[("files", (rule.target + ".md", body.encode(), "text/markdown"))],
            )
        )["items"][0]
        task = data(client.post(f"{cross.ZONE}/migration-tasks/{upload['task_id']}/run"))
        assert task["stage"] == "staged_candidate", task
        confirm(client, settings, task)
    build_release(client)
    runs = cross.migrate(client, "warehouse", model=_WarehouseGateway())
    assert len(runs) == 2 and all(r["phase"] == "merged" and r["proposal_id"] for r in runs), [
        (r["target"], r["blocker"]) for r in runs
    ]
    _receipts(factory)
    (pid,) = {r["proposal_id"] for r in runs}
    return data(client.get(f"{REVIEW}/items/{pid}"))


def _scheduled_release(warehouse, slot):
    client, gateway, factory, _ = warehouse
    state = client.app.state
    with factory() as db:
        previous = set(db.scalars(select(DtbPullBatch.batch_id)))
    assert run_due_pulls(state.engine, state.settings, gateway, now=slot) == 0
    deliver_pending(state.engine, state.settings)
    reconcile_delivered_batches(state.engine, state.settings)
    with factory() as db:
        batch = db.scalars(select(DtbPullBatch).where(DtbPullBatch.batch_id.not_in(previous))).one()
        assert (batch.trigger_mode, batch.status, batch.snapshot_status) == (
            "scheduled",
            "succeeded",
            "imported",
        )
        assert batch.build_job_id
        batch_id = batch.batch_id
    review.drain(state.engine, state.settings)
    with factory() as db:
        job = db.scalars(select(Build.job_id).where(Build.release_id.is_(None))).one()
    assert run_claimed_job(state.engine, job, settings=state.settings) == "succeeded"
    current = data(client.get("/api/v1/builds/proj_dw/jobs"))["current"]
    assert current["job_id"] == job and current["b_version"] == batch_id
    assert current["document_mode"] == "frozen" and not current["online_recall"]
    return current["release_id"]


def _read_asset(client, headers, project, ref):
    url = "/mcp/" + project
    result = call(
        client,
        headers,
        url=url,
        query=ref,
        top_k=5,
        zones=["C"] if project == "proj_kb" else ["A", "B", "C"],
    )
    assert not result["isError"], result
    response = result["structuredContent"]
    assert not response["a_zone_chunks"]
    if project == "proj_kb":
        assert not response["b_zone_tables"]
    hit = next(h for h in response["c_zone_hits"] if h["entity_ref"] == ref)
    assert hit["anchor"] == ref
    body = text(
        call(
            client,
            headers,
            "read_knowledge_doc",
            url,
            zone="C",
            path=hit["source_path"],
            anchor=ref,
        )
    )
    assert yaml.safe_load(body)["ref"] == ref
    return hit, body


def _check_pin(client, sa, release):
    from semantica_agent.modules.mcp.models import McpSession

    with Session(client.app.state.engine) as db:
        session = db.scalars(select(McpSession).filter_by(sa_id=sa)).one()
        assert session.searched_release == session.release_id == release


def _knowledge_only(kb, monkeypatch):
    client, settings = kb
    state = client.app.state
    accesses = []

    def observe(conn, cursor, statement, params, context, many):
        normalized = statement.replace('"', "").replace("`", "")
        if re.search(r"\b(?:from|join|into|update)\s+zone_b_[a-z0-9_]+\b", normalized, re.I):
            accesses.append(statement)
            return
        if re.search(
            r"\b(?:from|join|into|update)\s+dtb_pull_[a-z0-9_]+\b", normalized, re.I
        ) and not re.search(r"\bbackground_jobs\b", normalized, re.I):
            accesses.append(statement)

    from semantica_agent.modules.warehouse import snapshot_store

    def forbidden_snapshot(*args, **kwargs):
        pytest.fail("纯知识项目打开了 B 区快照目录")

    monkeypatch.setattr(snapshot_store, "_root", forbidden_snapshot)
    event.listen(state.engine, "before_cursor_execute", observe)

    class NoDtb:
        def __getattr__(self, name):
            accesses.append(name)
            raise AssertionError(name)

    monkeypatch.setattr(state, "dtb_gateway_client", NoDtb(), raising=False)
    try:
        settings.distillation_require_manual_approval = False
        engine, _, run = auto.setup(kb)
        assert run.frozen["b_snapshot_ref"] is None
        done = analyze(
            engine,
            settings,
            run.run_id,
            client=Gateway(),
            job=auto.dispatch(client, run, "knowledge"),
        )
        draft = data(client.get(f"{auto.QUEUE}/items/{done.proposal_id}"))
        assert draft["status"] == "approved"
        assert run_claimed_job(engine, draft["commit_job_id"], settings=settings) == "succeeded"
        release = build_release(client, project="proj_kb")
        with Session(engine) as db:
            published = db.scalars(select(Build).filter_by(release_id=release)).one()
            assert published.b_version is None
            assert all(n["zone"] != "B" for n in json.loads(published.manifest)["graph"])
        token, sa = account(client)
        headers = initialize(client, token)
        ref = draft["evidence_items"][0]["target_ref"]
        hit, body = _read_asset(client, headers, "proj_kb", ref)
        assert "非测试" in body and "出票" in body and "base_table_refs" not in hit
        _check_pin(client, sa, release)
    finally:
        event.remove(state.engine, "before_cursor_execute", observe)
    assert not accesses


@pytest.mark.parametrize("project", ["warehouse", "knowledge_only"])
def test_m14_e2e_publish_freeze_a_b_refresh_mcp_readback_and_pure_knowledge_isolation(
    request, project, monkeypatch
):
    from semantica_agent.modules.documents import snapshots
    from semantica_agent.modules.mcp import evidence

    if project == "knowledge_only":
        _knowledge_only(request.getfixturevalue("kb"), monkeypatch)
        return
    warehouse = request.getfixturevalue("warehouse")
    request.getfixturevalue("sources")
    client, gateway, factory, _ = warehouse
    item = _warehouse_proposal(warehouse)
    assert len(item["files"]) == 4
    docs = {f["file_path"].split("/")[0]: f for f in item["files"]}
    binding = docs["mappings"]["structured_doc"]["nonportable_extensions"][0]["data"]["bindings"][0]
    metric = docs["semantic_models"]["structured_doc"]["datasets"][0]["metrics"][0][
        "nonportable_extensions"
    ][0]["data"]
    topic = docs["knowledge"]
    saved = commit(client, item)
    assert saved["status"] == "committed" and saved["parent_commit_sha"] is None
    assert set(saved["file_paths"]) == {f["file_path"] for f in item["files"]}
    build_release(client)
    assert (
        data(client.get("/api/v1/builds/proj_dw/jobs"))["current"]["c_commit"]
        == saved["commit_sha"]
    )
    policy = set_archive_policy(client)
    assert (
        client.post(
            cross.ZONE + "/documents", files=[("files", ("new.md", b"new", "text/markdown"))]
        ).status_code
        == 409
    )
    start = datetime.now(UTC).replace(hour=2, minute=0, second=0, microsecond=0) + timedelta(days=1)
    data(client.put(KEY, json=dict(dev_key=secrets.token_urlsafe(24))))
    previous = policy["release_id"]
    for day in (0, 1):
        if day:
            gateway.tables_rows = [
                row for row in gateway.tables_rows if row["column_name"] != "paid_cny"
            ]
        else:
            gateway.tables_rows[0]["table_comment"] = "同结构例行更新"
        release = _scheduled_release(warehouse, start + timedelta(days=day))
        assert previous != release
        previous = release
        with monkeypatch.context() as patch:

            def forbidden(*args, **kwargs):
                pytest.fail("冻结后 MCP 回读了 A 区")

            patch.setattr(snapshots, "read_snapshot", forbidden)
            for module in (snapshots, evidence):
                patch.setattr(module, "verified_payload", forbidden)
            token, sa = account(
                client, suffix=f"read{day}", project="proj_dw", scope="knowledge_and_query"
            )
            headers = initialize(client, token, "/mcp/proj_dw")
            _, concept = _read_asset(client, headers, "proj_dw", binding["concept_ref"])
            assert TERMINAL.assertion in concept
            mapping_hit, fields = _read_asset(client, headers, "proj_dw", binding["ref"])
            assert mapping_hit["source_path"] == "c_zone/" + docs["mappings"]["file_path"]
            parsed_mapping = yaml.safe_load(fields)
            assert parsed_mapping["concept_ref"] == binding["concept_ref"]
            assert parsed_mapping["fields"] == binding["fields"]
            hit, body = _read_asset(client, headers, "proj_dw", metric["ref"])
            parsed_metric = yaml.safe_load(body)
            assert parsed_metric["display_name"] == "交易额" and parsed_metric["unit"] == "元"
            assert parsed_metric.get("description") and "订单" in parsed_metric["description"]
            assert parsed_metric["expression"]["sql"] == FORMULA
            (link,) = parsed_metric["references"]
            assert (
                link["ref"] == metric["knowledge_refs"][0]["ref"]
                and link["source_path"] == "c_zone/" + topic["file_path"]
            )
            assert link["section_count"] == 3
            sections = [
                text(
                    call(
                        client,
                        headers,
                        "read_knowledge_doc",
                        "/mcp/proj_dw",
                        zone="C",
                        path=link["source_path"],
                        anchor=anchor,
                    )
                )
                for anchor in (link["anchor"], "p2", "p3")
            ]
            assert BOUNDARY in sections[0]
            for paragraph, value in zip(sections[1:], (10, 20), strict=True):
                assert (
                    f"严格大于 {value}（不包含等于 {value}）" in paragraph and "可选" in paragraph
                )
            with factory() as db:
                build = db.scalars(select(Build).filter_by(release_id=release)).one()
                manifest = json.loads(build.manifest)
                assert build.c_commit == saved["commit_sha"]
                assert not any(c["zone"] == "A" for c in manifest["chunks"])
                assert manifest["b_version"] == build.b_version
                b_node = next(
                    n
                    for n in manifest["graph"]
                    if n["zone"] == "B" and n["payload"].get("table_fqn") == mapping.TABLE
                )
                b_cols = {c["name"] for c in b_node["payload"]["columns"]}
                assert ("paid_cny" in b_cols) is (day == 0)
            validation = call(
                client,
                headers,
                "validate_sql",
                "/mcp/proj_dw",
                sql=f"SELECT {FORMULA} FROM {mapping.TABLE}",
                dialect="Doris",
            )
            assert not validation["isError"], validation.get("content")
            checked = validation["structuredContent"]
            assert checked["target_refs"] == [metric["ref"]]
            assert checked["checks"]["syntax_readonly"]["passed"]
            catalog = checked["checks"]["catalog_schema"]
            if day:
                assert "base_table_refs" not in hit and "dialect_expressions" not in hit
                assert not checked["valid"] and checked["normalized_sql"] is None
                assert not catalog["passed"] and any(
                    mapping.TABLE + ".paid_cny" in e for e in catalog["missing_objects"]
                )
                exec_res = call(
                    client,
                    headers,
                    "execute_query",
                    "/mcp/proj_dw",
                    sql=f"SELECT {FORMULA} FROM {mapping.TABLE}",
                    dialect="Doris",
                )
                assert exec_res["isError"] or not exec_res.get("structuredContent", {}).get(
                    "execution_id"
                )
            else:
                assert (
                    checked["valid"]
                    and catalog["passed"]
                    and checked["normalized_sql"] == f"SELECT {FORMULA} FROM {mapping.TABLE}"
                )
                assert (
                    hit["base_table_refs"] == [mapping.TABLE]
                    and hit["dialect_expressions"]["doris"] == FORMULA
                )
            _check_pin(client, sa, release)
