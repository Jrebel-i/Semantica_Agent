"""S17.12 linked review fences and continuous recovery over native revisions."""

import pytest
from native_adp_helpers import build_release
from native_governance_helpers import prepare_warehouse
from sqlalchemy import select
from test_cross_doc_migration import MapClient, upload
from test_migration_delivery import (
    MAPPING,
    MODEL,
    ONTOLOGY,
    ROOT,
    TASKS,
    PlatformModels,
    baseline,
    decision,
    ok,
    review_files,
    scanned,
    synthesize,
)
from test_native_knowledge_topics import sources as sources
from test_zone_b_publication import warehouse as warehouse
from warehouse_build_helpers import _next

from semantica_agent.modules.distillation.feedback import Feedback
from semantica_agent.modules.distillation.semantic_pipeline import analyze
from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.jobs.usecases import claim_job


def test_replaced_feedback_hides_preview_and_ledger_and_prevents_adoption(warehouse, monkeypatch):
    client, _, factory, _ = warehouse
    baseline(warehouse, "gaps")
    prior = scanned(warehouse, "gaps", monkeypatch)
    preview, run, task = synthesize(warehouse, prior, adopt=False)
    pid = prior["proposal_id"]
    path = ROOT + "/items/" + pid
    ledger = ROOT + "/synthesis-reviews/" + pid + "?expected_revision=2"
    execution = ROOT + "/synthesis-runs/" + run["synthesis_run_id"]
    assert ok(client.get(ledger))["runs"][0]["phase"] == "merged"
    with factory.begin() as db:
        row = db.scalars(select(Feedback).filter_by(channel="gaps")).one()
        row.details = dict(row.details, proposal_id=None)
    for url in (
        path + "/re-reason",
        ledger,
        execution,
        execution + "/evidence",
        TASKS + "/" + task["task_id"],
    ):
        response = client.get(url)
        assert response.status_code == 409 and not response.json()["data"], url
    response = client.patch(
        path + "/draft", json=dict(expected_revision=2, preview_id=preview["preview_id"])
    )
    assert response.status_code == 409 and ok(client.get(path))["files"] == prior["files"]


def test_linked_rule_and_cross_file_dependencies_rechecked_before_approval(warehouse, monkeypatch):
    client = warehouse[0]
    release = baseline(warehouse, "coldstart")
    item = synthesize(warehouse, scanned(warehouse, "coldstart", monkeypatch))
    path = ROOT + "/items/" + item["proposal_id"]
    before = ok(client.get(path))
    files = {
        f["file_path"]: dict(
            file_path=f["file_path"], operation="update", structured_doc=f["structured_doc"]
        )
        for f in item["files"]
    }
    mapping = files[MAPPING]["structured_doc"]

    def patch(order):
        return client.patch(
            path + "/draft",
            json=dict(expected_revision=item["current_revision"], files=[files[k] for k in order]),
        )

    # #131. Changing file order must not hide a missing model or consume a revision.
    for missing in ("z", "removed_model", "z" * 63):
        mapping["semantic_model_ref"]["name"] = missing
        for order in (files, reversed(files)):
            assert patch(order).status_code == 422
            after = ok(client.get(path))
            for key in ("current_revision", "files", "decisions"):
                assert after[key] == before[key]
    mapping["semantic_model_ref"]["name"] = files[MODEL]["structured_doc"]["name"]
    files[ONTOLOGY]["structured_doc"]["annotations"]["semantica"]["rules"][0]["scope"] = "任意范围"
    edited = ok(patch(files))
    denied = client.post(path + "/decide", json=decision(edited))
    assert denied.status_code == 409 and denied.json()["code"] == "SYNTHESIS_UNRESOLVED"
    assert not ok(client.get(path))["decisions"]
    rejected = ok(
        client.post(
            path + "/decide", json=dict(decision(edited), action="reject", comment="口径不符")
        )
    )
    assert rejected["status"] == "rejected"
    assert ok(client.get("/api/v1/builds/proj_dw/jobs"))["current"]["release_id"] == release


@pytest.mark.parametrize("kind", ["process", "skip", "definition"])
def test_unedited_alignment_keeps_its_mapping_and_all_original_statements(warehouse, sources, kind):
    client, gateway, factory, _ = warehouse
    texts = {
        "process": ["订单支付后进入结算。"],
        "skip": ["会议签到。"],
        "definition": ["退款计入订单金额。", "订单金额中退款排除。"],
    }[kind]
    target = "订单金额" if kind == "definition" else "结算"
    for i, text in enumerate(texts):
        upload(client, f"说明{i}", [(target, kind, text)])
    prepare_warehouse(warehouse)
    next(r for r in gateway.tables_rows if r["column_name"] == "ticket_no")["column_comment"] = (
        "航司二字码"
    )
    _next(warehouse)
    build_release(client)
    entries = ok(client.post(ROOT + "/alignment/scan", json={}))["items"]
    pid = next(e["proposal_id"] for e in entries if e["target"] == "concept:air__carrier_code")
    path = ROOT + "/items/" + pid
    original = ok(client.get(path))
    scope = dict(mode="selected", target=target, proposal_id=pid, expected_revision=1)
    preview = ok(client.post(TASKS + "/preview", json=scope))
    task = ok(
        client.post(
            TASKS,
            json=dict(scope, preview_digest=preview["preview_digest"], idempotency_key="origin"),
        )
    )
    (run,) = ok(client.get(TASKS + "/" + task["task_id"]))["items"]
    with factory() as db:
        job = db.scalars(select(BackgroundJob.job_id).filter_by(kind="synthesis")).one()
    state = client.app.state
    analyze(
        state.engine,
        state.settings,
        run["synthesis_run_id"],
        client=MapClient(),
        job=claim_job(state.engine, job),
    )
    page = ok(client.get(ROOT + "/synthesis-reviews/" + pid + "?expected_revision=1"))
    assert ok(client.get(path))["files"] == original["files"]
    proposal = ok(client.get(path + "/re-reason"))
    if kind == "definition":
        assert proposal is None and page["runs"][0]["phase"] == "blocked"
        assert {r["rules"][0]["conflict_quote"] for r in page["items"]} == set(texts)
        assert len({r["anchor"]["doc_id"] for r in page["items"]}) == 2
        return
    draft = proposal["draft"]
    assert draft["files"] and page["items"][0]["rules"][0]["destination"] == (
        "topic" if kind == "process" else "skip"
    )
    adopted = ok(
        client.patch(
            path + "/draft", json=dict(expected_revision=1, preview_id=proposal["preview_id"])
        )
    )
    assert (
        original["files"][0] in adopted["files"]
        and adopted["pending_items"] == original["pending_items"]
    )
    assert {f["layer"] for f in adopted["files"]} == (
        {"mapping", "knowledge"} if kind == "process" else {"mapping"}
    )
    if kind == "process":
        (binding,) = adopted["impact_summary"]["topic_evidence"]
        assert binding["source_evidence_refs"][0]["doc_id"] == page["items"][0]["anchor"]["doc_id"]


def test_alignment_continues_twice_without_rebilling_completed_batches(warehouse):
    client, _, factory, _ = warehouse
    baseline(warehouse, "b_zone_alignment", extra_sources=11)
    rows = ok(client.post(ROOT + "/alignment/scan", json={}))["items"]
    prior = review_files(
        client, next(i for i in rows if i["target"] == "concept:air__carrier_code")
    )
    state = client.app.state
    budgets = state.settings.platform_model_budgets
    for name, limit in list(budgets.items()):
        budgets[name] = limit.model_copy(update={"output": 1350})
    scope = dict(
        mode="selected", target="有效订单", proposal_id=prior["proposal_id"], expected_revision=2
    )
    # The reference here has a real scan receipt, so a stale revision is the only defect.
    for revision in (1, 3):
        response = client.post(TASKS + "/preview", json=dict(scope, expected_revision=revision))
        assert response.status_code == 409 and response.json()["code"] == "SYNTHESIS_SCOPE_CHANGED"
    with factory() as db:
        from semantica_agent.core.errors import AppError
        from semantica_agent.modules.distillation.alignment import Target, _check_inputs
        from semantica_agent.modules.projects.models import Project

        target = db.scalars(select(Target).filter_by(proposal_id=prior["proposal_id"])).one()
        project = db.get(Project, target.project_id)
        db.expunge(project)
        assert _check_inputs(db, project, target.inputs).batch_id == target.inputs["b_version"]
        project.project_type = "knowledge_only"
        with pytest.raises(AppError) as wrong_type:
            _check_inputs(db, project, target.inputs)
        assert wrong_type.value.code == "ALIGNMENT_STALE"
    preview = ok(client.post(TASKS + "/preview", json=scope))
    task = ok(
        client.post(
            TASKS,
            json=dict(scope, preview_digest=preview["preview_digest"], idempotency_key="multi"),
        )
    )
    (run,) = ok(client.get(TASKS + "/" + task["task_id"]))["items"]
    rid = run["synthesis_run_id"]
    with factory() as db:
        job = db.scalars(select(BackgroundJob.job_id).filter_by(kind="synthesis")).one()
    model = PlatformModels()
    path = ROOT + "/items/" + prior["proposal_id"]
    for count in (6, 12, 13):
        analyze(state.engine, state.settings, rid, client=model, job=claim_job(state.engine, job))
        page = ok(
            client.get(ROOT + "/synthesis-reviews/" + prior["proposal_id"] + "?expected_revision=2")
        )
        (run,) = page["runs"]
        assert run["usage"]["batches"] == run["coverage"]["verified"] == count, run
        assert run["usage"]["requests"] == len(model.requests) == count * 2
        sent = {(role, s["id"]) for role, body in model.requests for s in body["sources"]}
        verified = {
            i["fingerprint"] for i in page["items"] if i["status"] in {"VERIFIED", "MERGED"}
        }
        assert len(sent) == 2 * count and {source for _, source in sent} == verified
        assert ok(client.get(path))["files"] == prior["files"]
        if count < 13:
            assert run["phase"] == "blocked" and "续扫" in run["blocker"]
            url = ROOT + "/synthesis-runs/" + rid + "/resume"
            request = dict(expected_version=run["version"], idempotency_key=f"next-{count}")
            receipt = ok(client.post(url, json=request))
            assert ok(client.post(url, json=request)) == receipt
            job = receipt["job_id"]
    assert run["phase"] == "merged" and run["coverage"]["routed_statements"] == 13
    assert len(ok(client.get(path + "/re-reason"))["draft"]["files"]) == 3
