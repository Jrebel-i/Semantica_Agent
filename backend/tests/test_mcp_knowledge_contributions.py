"""ADR 0003. Exercise the external MCP contract through Streamable HTTP."""

import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest
import test_pg_store as store
from jsonschema import Draft202012Validator
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_build_incremental import execute, submit
from test_chat_sessions import chat as chat
from test_commit_group_s07_v2 import batch, decision, draft
from test_document_snapshots import kb as kb
from test_document_snapshots import publish_version
from test_feedback import GAP
from test_project_mcp import ACCOUNTS, URL, account, call, initialize, rpc, tool_schemas
from test_zone_b_publication import warehouse as warehouse
from test_zone_c_git_commit import _seed_user_headers

from semantica_agent.modules.distillation.evolution_models import ProjectEvolutionPolicy
from semantica_agent.modules.distillation.feedback import Feedback, Mention
from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.mcp import feedback_context, rate_limit
from semantica_agent.modules.mcp.models import McpSession


# Both workflows provision the same project and infrastructure identifiers.
@pytest.fixture
def sandbox_pg(tmp_path_factory):
    yield from store.sandbox.isolated_postgres(tmp_path_factory)


pg_warehouse = store.pg_warehouse

PID = "proj_kb"
CORR = "submit_knowledge_correction"
SUPP = "submit_knowledge_supplement"
STATUS = "get_feedback_status"
TARGET = "concept:shop9__region"
CORRECTION = dict(target_entity_ref=TARGET, reason="范围不明确", expected_definition="按门店归属地")
SUPPLEMENT = dict(
    concept_name="退款周期",
    contribution_kind="concept",
    reason="缺少口径",
    expected_definition="按自然日计算",
)
CONTRACT = (
    Path(__file__).resolve().parents[2] / "init" / "Semantica Api And Mcp Contracts.md"
).read_text()


def output_schema(heading):
    return Draft202012Validator(
        json.loads(CONTRACT.split(heading)[1].split("```json")[1].split("```")[0])
    )


SUBMISSION_SCHEMA = output_schema("##### 两项提交工具的共同校验与输出")
STATUS_SCHEMA = output_schema("##### 本人回执输出")


def policy(client, enabled=True, pid=PID, **values):
    with Session(client.app.state.engine) as db, db.begin():
        db.merge(
            ProjectEvolutionPolicy(
                project_id=pid, allow_mcp_knowledge_contributions=enabled, **values
            )
        )


def ok(client, h, name, url=URL, **args):
    result = call(client, h, name, url, **args)
    assert not result["isError"], result
    data = result["structuredContent"]
    assert json.loads(result["content"][0]["text"]) == data
    if name in (CORR, SUPP):
        SUBMISSION_SCHEMA.validate(data)
        assert data["user_facing_notice"] == result["content"][1]["text"]
    if name == STATUS:
        STATUS_SCHEMA.validate(data)
    return data


def denied(client, h, name, code, url=URL, **args):
    result = call(client, h, name, url, **args)
    assert result["isError"] and result["content"][0]["text"].split(" · ")[0] == code, result


def snapshot(client, h):
    with Session(client.app.state.engine) as db:
        ctx = db.get(McpSession, hashlib.sha256(h["Mcp-Session-Id"].encode()).hexdigest())
        return ctx.revision, ctx.decision, ctx.release_id, ctx.searched_release


@pytest.fixture
def published(kb):
    client, _ = kb
    item = draft(client, PID, 9)
    execute(client, batch(client, PID, [decision(item)])["commit_job_id"])
    execute(client, submit(client, "full"))
    policy(client)
    h = initialize(client, account(client, contributions=True)[0])
    hits = ok(client, h, "search_knowledge", query=TARGET, zones=["C"])["c_zone_hits"]
    assert TARGET in {hit["entity_ref"] for hit in hits}
    return client, h


def test_m01_m03_live_catalog_and_direct_calls(kb):
    client, _ = kb
    schemas = tool_schemas()
    default = [*list(schemas)[:10], STATUS]
    for grant in (False, True):
        h = initialize(client, account(client, str(grant).lower(), contributions=grant)[0])
        for enabled in (False, True, False):
            policy(client, enabled)
            allowed = enabled and grant
            tools = rpc(client, h, "tools/list").json()["result"]["tools"]
            assert [t["name"] for t in tools] == (list(schemas) if allowed else default)
            assert all(t["inputSchema"] == schemas[t["name"]] for t in tools)
            for name, args in ((CORR, CORRECTION), (SUPP, SUPPLEMENT)):
                denied(
                    client,
                    h,
                    name,
                    "SEARCH_REQUIRED" if allowed else "MCP_CONTRIBUTIONS_DISABLED",
                    **args,
                )
                denied(client, h, name, "INVALID_TOOL_ARGUMENTS", **args, source_kind="forged")
            assert ok(client, h, STATUS) == {"items": [], "has_more": False}


def test_m04_reject_old_round_and_unverified_targets(published, monkeypatch):
    client, h = published
    for ref, code in (
        ("metric:shop9__absent", "FEEDBACK_TARGET_NOT_VERIFIED"),
        ("rule:shop9__region", "FEEDBACK_TARGET_UNSUPPORTED"),
        ("bad", "INVALID_TOOL_ARGUMENTS"),
    ):
        denied(client, h, CORR, code, **dict(CORRECTION, target_entity_ref=ref))
    read = feedback_context.read_for_search

    def quarantined(*args, **kwargs):
        release = read(*args, **kwargs)
        release.manifest["quarantine"][TARGET] = ["已废弃：定义替换"]
        return release

    with monkeypatch.context() as patch:
        patch.setattr(feedback_context, "read_for_search", quarantined)
        denied(client, h, CORR, "FEEDBACK_TARGET_NOT_VERIFIED", **CORRECTION)
    ok(client, h, "search_knowledge", query="其他问题", zones=["A"])
    denied(client, h, CORR, "FEEDBACK_TARGET_NOT_VERIFIED", **CORRECTION)
    denied(client, h, SUPP, "SEARCH_REQUIRED", **SUPPLEMENT)
    assert not ok(client, h, STATUS)["items"]


def test_m04_all_twenty_hits_are_eligible():
    hits = [{"entity_ref": f"binding:shop__b{i:02d}"} for i in range(20)] + [
        {"entity_ref": "concept:shop__area0"},
        {"entity_ref": "metric:finance__monthly_customer_retention_rate"},
    ]
    projection = feedback_context.project_evidence(
        {"c_zone_hits": hits}, SimpleNamespace(selected_refs=[], options=[]), ["C"], "区域"
    )
    assert len(projection["refs"]) == 20
    assert projection["correctable_refs"] == [
        "concept:shop__area0",
        "metric:finance__monthly_customer_retention_rate",
    ]


def test_cli_revocation_after_preflight_blocks_under_lock(published, monkeypatch):
    from semantica_agent.modules.distillation.evolution_models import (
        CliEvolutionClue,
        EvolutionRevisionSource,
        EvolutionSignal,
    )
    from semantica_agent.modules.distillation.models import DistillationRevision
    from semantica_agent.modules.iam.usecases import _utc_now

    client, h = published
    before = snapshot(client, h)
    read = feedback_context.read_for_search
    injected = []

    # CLI consent changes after preflight succeeds, before the project lock.
    with Session(client.app.state.engine) as db, db.begin():
        rev = db.scalar(select(DistillationRevision).filter_by(project_id=PID))
        ctx = db.get(McpSession, hashlib.sha256(h["Mcp-Session-Id"].encode()).hexdigest())
        db.add(
            CliEvolutionClue(
                clue_id="clue_race",
                project_id=PID,
                user_id=ctx.user_id,
                question_redacted="确认口径",
                state="ACTIVE",
                created_at=_utc_now(),
            )
        )
        db.add(
            EvolutionSignal(
                signal_id="sig_race",
                source_key="cli:clue_race",
                source_ref="clue_race",
                project_id=PID,
                channel="cli",
                created_at=_utc_now(),
                evidence_role="USAGE_HINT",
            )
        )
        db.flush()
        db.add(
            EvolutionRevisionSource(
                id="rev_src_race",
                project_id=PID,
                proposal_id=rev.proposal_id,
                revision_id=rev.revision_id,
                signal_id="sig_race",
                source_type="cli_clue",
                source_id="clue_race",
                evidence_role="USAGE_HINT",
                frozen_at=_utc_now(),
            )
        )

    def revoke_clue_after_preflight(*args, **kwargs):
        release = read(*args, **kwargs)
        if not injected:
            injected.append(True)
            with Session(client.app.state.engine) as db, db.begin():
                db.get(CliEvolutionClue, "clue_race").state = "REVOKED"
        return release

    with monkeypatch.context() as patch:
        patch.setattr(feedback_context, "read_for_search", revoke_clue_after_preflight)
        denied(client, h, CORR, "FEEDBACK_TARGET_NOT_VERIFIED", **CORRECTION)
    assert snapshot(client, h) == before
    with Session(client.app.state.engine) as db:
        assert not db.scalars(select(Mention)).all()
        assert not db.scalars(select(BackgroundJob).filter_by(kind="feedback.draft")).all()


def test_expired_legacy_join_proof_does_not_block_correction(warehouse, monkeypatch):
    from datetime import timedelta

    from test_cli_clarifications import resolve
    from test_mcp_metadata import URL as dw
    from test_native_scoped_metrics import GMV, OTHER, TOTAL, approved_pair

    from semantica_agent.modules.iam.usecases import _utc_now
    from semantica_agent.modules.projects.models import Project
    from semantica_agent.modules.projects.pg_scope import authorize_evolution_scope
    from semantica_agent.modules.warehouse.publication import latest_success

    client, _, factory, _ = warehouse
    approved_pair(warehouse)
    with factory.begin() as db:
        owner = db.get(Project, "proj_dw").created_by
        authorize_evolution_scope(db, project_id="proj_dw", actor_user_id=owner, action="write")
        db.merge(
            ProjectEvolutionPolicy(project_id="proj_dw", allow_mcp_knowledge_contributions=True)
        )
        batch = latest_success(db, "proj_dw", summary=True)
        batch_id, manifest_sha = batch.batch_id, batch.manifest_sha256
    token, _ = account(client, project="proj_dw", contributions=True)
    h = initialize(client, token, dw)
    ok(client, h, "search_knowledge", dw, query="GMV", zones=["B", "C"], top_k=20)
    options = [dict(key=r, title=r, description=r, evidence_ref=r) for r in (GMV, OTHER, TOTAL)]
    card = ok(client, h, "request_clarification", dw, question="选择成交金额", options=options)
    assert resolve(client, "proj_dw", card, TOTAL).is_success

    (table,) = ok(client, h, "describe_tables", dw, table_fqns=["hive.air_dw.eligible_orders"])[
        "tables"
    ]
    (join,) = table["recommended_join_keys"]
    assert join["to"] == "hive.air_dw.other_orders"
    assert join["keys"] == [["order_no", "order_no"]]
    join_ref = join["ref"]
    report_digest = "a" * 64
    now = _utc_now()
    proof = dict(
        report_sha256=report_digest,
        verified_at=(now - timedelta(hours=1)).isoformat(),
        expires_at=(now - timedelta(minutes=5)).isoformat(),
        scope=dict(
            project_id="proj_dw",
            batch_id=batch_id,
            ref=join_ref,
            source_sha256=manifest_sha,
        ),
    )
    read = feedback_context.read_for_search

    def inject_join(*args, **kwargs):
        release = read(*args, **kwargs)
        release.manifest["join_proofs"] = {join_ref: proof}
        release.manifest["evidence"][TOTAL]["sources"].append(join_ref)
        return release

    monkeypatch.setattr(feedback_context, "read_for_search", inject_join)
    receipt = ok(client, h, CORR, dw, **dict(CORRECTION, target_entity_ref=TOTAL))
    assert receipt["source_kind"] == "mcp_correction"
    assert receipt["requires_manual_review"] is True


def test_b2_b3_appended_and_long_target_refs_succeed(published, monkeypatch):
    from sqlalchemy import text

    client, h = published
    long_target = "metric:finance__monthly_customer_retention_rate"
    read = feedback_context.read_for_search
    lock_checked = []

    def with_long_target(*args, **kwargs):
        release = read(*args, **kwargs)
        # Prove read_for_search runs outside any Project write lock / open transaction.
        with client.app.state.engine.connect() as conn:
            conn.execute(text("BEGIN IMMEDIATE"))
            conn.execute(text("ROLLBACK"))
        lock_checked.append(True)
        release.manifest["graph"] = [
            *release.manifest["graph"],
            {"id": long_target, "zone": "C", "kind": "metric", "payload": {}},
        ]
        return release

    with Session(client.app.state.engine) as db, db.begin():
        ctx = db.get(McpSession, hashlib.sha256(h["Mcp-Session-Id"].encode()).hexdigest())
        grant = dict(ctx.evidence[TARGET])
        ctx.evidence = dict(ctx.evidence, **{long_target: grant})
        projection = dict(ctx.decision["feedback_context"])
        # Simulate 20 binding refs filling refs[:20] while choices.assess appended long_target.
        projection["refs"] = [f"binding:shop__b{i:02d}" for i in range(20)]
        projection["correctable_refs"] = [TARGET, long_target]
        ctx.decision = dict(ctx.decision, feedback_context=projection)

    monkeypatch.setattr(feedback_context, "read_for_search", with_long_target)
    # Free-text question with a 32-char token is still rejected.
    denied(
        client,
        h,
        CORR,
        "INVALID_TOOL_ARGUMENTS",
        target_entity_ref=long_target,
        question="token=" + "a" * 36,
        reason="口径偏差",
        expected_definition="按月留存计算",
    )
    row = ok(
        client,
        h,
        CORR,
        target_entity_ref=long_target,
        reason="口径偏差",
        expected_definition="按月留存计算",
    )
    assert lock_checked == [True, True]
    with Session(client.app.state.engine) as db:
        saved = db.get(Feedback, row["item_id"])
        assert saved.details["question"] == f"纠正知识定义:{long_target}"
        assert saved.details["target_entity_ref"] == long_target


def test_m05_m08_zero_hits_and_distinct_scopes(kb):
    client, settings = kb
    publish_version(client, settings)
    execute(client, submit(client, "full"))
    policy(client)
    h = initialize(client, account(client, contributions=True)[0])
    query = "尚未收录的术语"
    assert not ok(client, h, "search_knowledge", query=query, zones=["C"])["c_zone_hits"]
    ids = set()
    for domain, start in (("shop", "2026-01-01"), ("sales", "2026-01-01"), ("shop", "2026-02-01")):
        row = ok(client, h, SUPP, **SUPPLEMENT, domain_key=domain, effective_from=start)
        ids.add(row["item_id"])
        with Session(client.app.state.engine) as db:
            mention = db.scalar(select(Mention).filter_by(receipt_id=row["receipt_id"]))
            assert mention.source_ref.startswith("mcp_supp:")
            assert mention.fields["question"] == "主动补充知识:退款周期"
            assert (
                mention.fields["searched_scope"]
                == snapshot(client, h)[1]["feedback_context"]["searched_scope"]
            )
            assert query not in str(mention.fields)
    assert len(ids) == 3
    assert ok(client, h, STATUS, limit=2)["has_more"]
    assert len(ok(client, h, STATUS, limit=1.0)["items"]) == 1


def test_m06_m07_m09_m13_opposing_claims_replay_and_manual_review(published):
    client, h = published
    policy(client)
    before = snapshot(client, h)
    first = ok(client, h, CORR, **CORRECTION)
    assert first["registration_kind"] == "created" and first["auto_draft_triggered"]
    assert not first["query_plan_invalidated"]
    second = ok(client, h, CORR, **dict(CORRECTION, expected_definition="按客户归属地"))
    assert first["item_id"] == second["item_id"] and second["registration_kind"] == "merged"
    assert first["receipt_id"] != second["receipt_id"]
    replay = ok(client, h, CORR, **dict(CORRECTION, reason=" 范围不明确 "))
    assert replay["receipt_id"] == first["receipt_id"] and replay["registration_kind"] == "replayed"
    assert not replay["auto_draft_triggered"]
    supplement = ok(client, h, SUPP, **SUPPLEMENT)
    assert snapshot(client, h)[1:] == before[1:]
    with Session(client.app.state.engine) as db:
        row = db.get(Feedback, first["item_id"])
        assert row.trigger_count == 2 and row.details["alternatives"] == ["按客户归属地"]
        assert row.details["question"] == "纠正知识定义:" + TARGET
        assert (
            row.details["requires_manual_review"]
            and db.get(Feedback, supplement["item_id"]).details["requires_manual_review"]
        )
        assert len(db.scalars(select(BackgroundJob).filter_by(kind="feedback.draft")).all()) == 2
        ref = (
            "mcp_corr:"
            + hashlib.sha256(
                f"{db.scalar(select(McpSession)).session_hash}:{before[1]['turn_id']}".encode()
            ).hexdigest()[:32]
        )
        assert len(db.scalars(select(Mention).filter_by(source_ref=ref)).all()) == 2
    ok(client, h, "search_knowledge", query="其他问题")


def test_m11_pure_project_and_invalid_fields(published):
    client, h = published
    for name, args in (
        (CORR, CORRECTION),
        (SUPP, SUPPLEMENT),
        (SUPP, dict(SUPPLEMENT, contribution_kind="mapping")),
    ):
        denied(
            client,
            h,
            name,
            "PROJECT_NO_WAREHOUSE_ZONE",
            **args,
            candidate_b_tables=["test.shop.orders"],
        )
    for extra in (
        dict(reason=" "),
        dict(effective_from="2026-02-29"),
        dict(effective_from="2026-01-02", effective_to="2026-01-01"),
        dict(contribution_kind="mapping"),
        dict(searched_scope="伪造"),
    ):
        denied(client, h, SUPP, "INVALID_TOOL_ARGUMENTS", **dict(SUPPLEMENT, **extra))
    assert not ok(client, h, STATUS)["items"]


def test_m12_budget_and_shared_limits(published, monkeypatch):
    from semantica_agent.modules.distillation import feedback
    from semantica_agent.modules.projects.models import Project

    client, h = published
    policy(client, daily_llm_call_budget=0)
    monkeypatch.setattr(rate_limit, "SOURCE_LIMIT", 2)
    monkeypatch.setattr(rate_limit, "GATEWAY_LIMIT", 5)
    # Web mentions do not consume the external MCP 20/min persistent quota.
    with Session(client.app.state.engine) as db, db.begin():
        ctx = db.get(McpSession, hashlib.sha256(h["Mcp-Session-Id"].encode()).hexdigest())
        project = db.get(Project, PID)
        for idx in range(2):
            feedback.register(
                db,
                project=project,
                uid=ctx.user_id,
                channel="gaps",
                ref=f"{idx:064x}",
                release=ctx.release_id,
                backend=ctx.backend,
                question=f"Web 缺口 {idx}",
                missing=[f"Web 概念 {idx}"],
                searched=["C"],
            )
    for name, args in ((CORR, CORRECTION), (SUPP, SUPPLEMENT)):
        row = ok(client, h, name, **args)
        assert row["status"] == "BUDGET_EXHAUSTED" and not row["auto_draft_triggered"]
    assert ok(client, h, SUPP, **SUPPLEMENT)["receipt_id"] == row["receipt_id"]
    denied(client, h, SUPP, "FEEDBACK_RATE_LIMITED", **SUPPLEMENT, domain_key="new")
    denied(client, h, "report_knowledge_gap", "GAP_SOURCE_QUOTA", **GAP)
    denied(client, h, CORR, "FEEDBACK_RATE_LIMITED", **CORRECTION)
    denied(client, h, "report_knowledge_gap", "GAP_RATE_LIMITED", **GAP)
    assert len(ok(client, h, STATUS)["items"]) == 2


def member(client, settings, pid=PID):
    user = _seed_user_headers(settings, user_id="peer", username="peer", role_id="user")
    assert client.put(
        f"/api/v1/projects/{pid}/members",
        json=dict(expected_version=1, members=[dict(user_id="peer", role_id="user")]),
    ).is_success
    return initialize(
        client, account(client, "peer", pid, headers=user, contributions=True)[0], f"/mcp/{pid}"
    )


def test_m10_ordinary_member_without_original_gets_review(chat, monkeypatch):
    from test_chat_runs import setup

    from semantica_agent.modules.distillation import investigation
    from semantica_agent.modules.jobs.usecases import run_claimed_job

    client, _, _ = setup(chat)
    policy(client, pid="kb_gamma")
    h = member(client, chat[1], "kb_gamma")
    url = "/mcp/kb_gamma"
    ok(client, h, "search_knowledge", url, query="退款周期", zones=["C"])
    row = ok(client, h, SUPP, url, **SUPPLEMENT)
    with Session(client.app.state.engine) as db:
        job = db.get(Feedback, row["item_id"]).job_id
    monkeypatch.setattr(
        investigation.HttpInvestigator,
        "complete",
        lambda *a, **kw: dict(definition="", citations=[]),
    )
    assert run_claimed_job(client.app.state.engine, job, settings=chat[1]) == "succeeded"
    (item,) = ok(client, h, STATUS, url)["items"]
    assert item["proposal_created"] and item["investigation_status"] == "UNRESOLVED"
    assert item["status"] == "in_review" and item["receipt_id"] == row["receipt_id"]


def test_m02_m14_m15_confirmation_clarification_and_status(warehouse):
    check_plan_lifecycle(warehouse)


@store.pytestmark
def test_m14_postgres_plan_and_contribution_in_one_transaction(pg_warehouse, monkeypatch):
    from semantica_agent.modules.builds import indexes

    monkeypatch.setattr(
        indexes, "open_embedder", lambda *args: lambda texts: [[1, 2, 3] for _ in texts]
    )
    check_plan_lifecycle(pg_warehouse)


@store.pytestmark
def test_b4_m22_postgres_project_lock_contention_and_preflight(pg_warehouse, monkeypatch):
    from test_cli_clarifications import resolve
    from test_mcp_metadata import URL as dw
    from test_native_scoped_metrics import GMV, OTHER, TOTAL, approved_pair

    from semantica_agent.modules.builds import indexes
    from semantica_agent.modules.projects.models import Project
    from semantica_agent.modules.projects.pg_scope import authorize_evolution_scope

    monkeypatch.setattr(
        indexes, "open_embedder", lambda *args: lambda texts: [[1, 2, 3] for _ in texts]
    )
    client, _, factory, _ = pg_warehouse
    approved_pair(pg_warehouse)
    with factory.begin() as db:
        owner = db.get(Project, "proj_dw").created_by
        authorize_evolution_scope(db, project_id="proj_dw", actor_user_id=owner, action="write")
        db.merge(
            ProjectEvolutionPolicy(project_id="proj_dw", allow_mcp_knowledge_contributions=True)
        )
    token, _ = account(client, project="proj_dw", scope="knowledge_read", contributions=True)
    h = initialize(client, token, dw)
    ok(client, h, "search_knowledge", dw, query="GMV", zones=["B", "C"], top_k=20)
    options = [dict(key=r, title=r, description=r, evidence_ref=r) for r in (GMV, OTHER, TOTAL)]
    card = ok(client, h, "request_clarification", dw, question="选择成交金额", options=options)
    assert resolve(client, "proj_dw", card, TOTAL).is_success

    preflight_done = Event()
    orig_read = feedback_context.read_for_search

    def observed_read(*args, **kwargs):
        release = orig_read(*args, **kwargs)
        preflight_done.set()
        return release

    monkeypatch.setattr(feedback_context, "read_for_search", observed_read)
    # Hold the PostgreSQL Project row lock on a separate connection; preflight must
    # complete without blocking on it, and disabling policy before release must reject.
    with ThreadPoolExecutor(1) as pool:
        with factory.begin() as blocker:
            project = blocker.get(Project, "proj_dw", with_for_update=True, populate_existing=True)
            authorize_evolution_scope(
                blocker, project_id="proj_dw", actor_user_id=project.created_by, action="write"
            )
            pending = pool.submit(
                call,
                client,
                h,
                CORR,
                dw,
                target_entity_ref=TOTAL,
                reason="口径偏差",
                expected_definition="按税后成交额",
            )
            assert preflight_done.wait(20), "read_for_search blocked on Project lock"
            blocker.merge(
                ProjectEvolutionPolicy(
                    project_id="proj_dw", allow_mcp_knowledge_contributions=False
                )
            )
        # Lock released on commit; waiting writer wakes up and observes policy disabled.
        result = pending.result(timeout=20)
    assert result["isError"] and "MCP_CONTRIBUTIONS_DISABLED" in str(result), result
    with factory() as db:
        assert not db.scalars(select(Mention)).all()
        assert not db.scalars(select(BackgroundJob).filter_by(kind="feedback.draft")).all()


def check_plan_lifecycle(warehouse):
    import secrets

    from test_cli_clarifications import resolve
    from test_cli_execution import confirm
    from test_mcp_metadata import URL as dw
    from test_mcp_validation_parity import web_grant
    from test_native_scoped_metrics import GMV, OTHER, SELECT, TOTAL, approved_pair
    from test_query_sample import KEY

    from semantica_agent.modules.projects.models import Project
    from semantica_agent.modules.projects.pg_scope import authorize_evolution_scope

    client, _, factory, _ = warehouse
    read, _, _ = approved_pair(warehouse)
    with factory.begin() as db:
        owner = db.get(Project, "proj_dw").created_by
        authorize_evolution_scope(db, project_id="proj_dw", actor_user_id=owner, action="write")
        db.merge(
            ProjectEvolutionPolicy(project_id="proj_dw", allow_mcp_knowledge_contributions=True)
        )
    assert client.put(KEY, json=dict(dev_key=secrets.token_urlsafe(24))).is_success
    token, _ = account(client, project="proj_dw", scope="knowledge_and_query", contributions=True)
    h = initialize(client, token, dw)
    web = initialize(client, web_grant(client, factory, read()), dw)
    assert len(rpc(client, web, "tools/list", url=dw).json()["result"]["tools"]) == 10
    for name, args in ((STATUS, {}), (CORR, CORRECTION), (SUPP, SUPPLEMENT)):
        denied(client, web, name, "TOOL_UNAVAILABLE", dw, **args)
    ok(client, h, "search_knowledge", dw, query="GMV", zones=["B"])
    denied(client, h, SUPP, "SEARCH_REQUIRED", dw, **SUPPLEMENT)
    ok(client, h, "search_knowledge", dw, query="GMV", zones=["B", "C"], top_k=20)
    options = [dict(key=r, title=r, description=r, evidence_ref=r) for r in (GMV, OTHER, TOTAL)]
    card = ok(client, h, "request_clarification", dw, question="选择成交金额", options=options)
    # Exercise the plan fence independently of cross-dataset JOIN validation.
    correction = dict(CORRECTION, target_entity_ref=GMV)
    denied(client, h, CORR, "CLARIFICATION_REQUIRED", dw, **correction)
    assert resolve(client, "proj_dw", card, GMV).is_success
    denied(
        client,
        h,
        CORR,
        "FEEDBACK_TARGET_NOT_VERIFIED",
        dw,
        **dict(correction, target_entity_ref=OTHER),
    )
    sql = dict(sql=SELECT, dialect="Presto")
    validation = ok(client, h, "validate_sql", dw, **sql)
    assert validation["valid"], validation
    confirm(client)
    row = ok(client, h, CORR, dw, **correction)
    assert row["query_plan_invalidated"]
    assert call(client, h, "execute_query", dw, **sql)["isError"]
    assert ok(client, h, "validate_sql", dw, **sql)["valid"]
    plan = confirm(client)
    before = snapshot(client, h)
    assert not ok(client, h, CORR, dw, **correction)["query_plan_invalidated"]
    assert ok(client, h, STATUS, dw)["items"]
    denied(
        client,
        h,
        SUPP,
        "INVALID_TOOL_ARGUMENTS",
        dw,
        **SUPPLEMENT,
        candidate_b_tables=["hive.air_dw.eligible_orders", "test.shop.absent"],
    )
    assert snapshot(client, h) == before
    plans = client.get("/api/v1/chat/plans?project_id=proj_dw").json()["data"]["items"]
    assert plans[0]["plan_id"] == plan["plan_id"] and plans[0]["confirmed"] is True
    mapping = dict(
        SUPPLEMENT, contribution_kind="mapping", candidate_b_tables=["hive.air_dw.eligible_orders"]
    )
    assert ok(client, h, SUPP, dw, **mapping)["query_plan_invalidated"]


def test_m15_m16_m17_m18_m19_private_receipts_and_release_rollback(kb):
    from test_build_rollback import _rollback_url, _two_releases

    from semantica_agent.modules.distillation.models import DistillationProposal

    client, settings = kb
    old, current = _two_releases(client, settings)
    policy(client)
    auth, _ = account(client, contributions=True)
    owner = initialize(client, auth)
    peer = member(client, settings)
    for h in (owner, peer):
        ok(client, h, "search_knowledge", query="退款", zones=["C"])
    first = ok(client, owner, SUPP, **SUPPLEMENT)
    other = ok(client, peer, SUPP, **dict(SUPPLEMENT, expected_definition="按工作日计算"))
    assert first["item_id"] == other["item_id"]
    policy(client, False)
    fresh = initialize(client, auth)
    before = snapshot(client, fresh)
    assert before[1:] == (None, None, None)
    for h, own, foreign in ((fresh, first, other), (peer, other, first)):
        denied(client, h, STATUS, "FEEDBACK_NOT_FOUND", receipt_id=foreign["receipt_id"])
        denied(
            client,
            h,
            STATUS,
            "INVALID_TOOL_ARGUMENTS",
            receipt_id=own["receipt_id"],
            item_id=own["item_id"],
        )
        denied(client, h, STATUS, "INVALID_TOOL_ARGUMENTS", receipt_id=own["receipt_id"], limit=1)
        (item,) = ok(client, h, STATUS, item_id=own["item_id"])["items"]
        assert item["receipt_id"] == own["receipt_id"]
        denied(client, h, SUPP, "MCP_CONTRIBUTIONS_DISABLED", **SUPPLEMENT)
    proposal_id = draft(client, PID, 8)["proposal_id"]
    with Session(client.app.state.engine) as db, db.begin():
        proposal = db.get(DistillationProposal, proposal_id)
        proposal.approved_revision = 1
        accepted = db.scalar(select(Mention).filter_by(receipt_id=first["receipt_id"]))
        accepted.personal_disposition = "partially_accepted"
        accepted.fields = dict(
            accepted.fields, approved_revision=1, approved_proposal_id=proposal_id
        )
        db.scalar(
            select(Mention).filter_by(receipt_id=other["receipt_id"])
        ).personal_disposition = "rejected"

    def receipt():
        return ok(client, fresh, STATUS, receipt_id=first["receipt_id"])["items"][0]

    assert receipt()["status"] == "in_review" and receipt()["adopted_release_id"] is None
    assert receipt()["adoption"] == "partially_accepted"
    assert ok(client, peer, STATUS)["items"][0]["status"] == "not_adopted"
    with Session(client.app.state.engine) as db, db.begin():
        db.get(DistillationProposal, proposal_id).approved_revision = None
        accepted = db.scalar(select(Mention).filter_by(receipt_id=first["receipt_id"]))
        assert accepted.adopted_release_id is None
        accepted.adopted_release_id = current
    assert receipt()["status"] == "adopted_effective"
    assert client.post(_rollback_url(old), json=dict(expected_release_id=current)).is_success
    assert receipt()["status"] == "rolled_back"
    assert snapshot(client, fresh) == before


def test_b1_bidirectional_web_and_mcp_gap_merge_isolated(published):
    from semantica_agent.modules.distillation import feedback
    from semantica_agent.modules.projects.models import Project

    client, h = published
    auth, _ = account(client, "second", contributions=True)
    h2 = initialize(client, auth)
    ok(client, h2, "search_knowledge", query=TARGET, zones=["C"])
    web_first_gap = dict(GAP, user_question="Web 先报缺口", missing_concepts=["退单率"])
    mcp_first_gap = dict(GAP, user_question="MCP 先报缺口", missing_concepts=["改签率"])

    with Session(client.app.state.engine) as db, db.begin():
        ctx = db.get(McpSession, hashlib.sha256(h["Mcp-Session-Id"].encode()).hexdigest())
        project = db.get(Project, PID)
        web_row_1, web_receipt_1 = feedback.register(
            db,
            project=project,
            uid=ctx.user_id,
            channel="gaps",
            ref="1" * 64,
            release=ctx.release_id,
            backend=ctx.backend,
            question=web_first_gap["user_question"],
            missing=web_first_gap["missing_concepts"],
            searched=[web_first_gap["searched_scope"]],
        )
        web_id_1 = web_row_1.item_id
        web_receipt_id_1 = web_receipt_1.receipt_id

    mcp_after_web = ok(client, h, "report_knowledge_gap", **web_first_gap)
    assert mcp_after_web["gap_id"] == web_id_1
    mcp_first = ok(client, h2, "report_knowledge_gap", **mcp_first_gap)

    with Session(client.app.state.engine) as db, db.begin():
        ctx2 = db.get(McpSession, hashlib.sha256(h2["Mcp-Session-Id"].encode()).hexdigest())
        project = db.get(Project, PID)
        web_row_2, web_receipt_2 = feedback.register(
            db,
            project=project,
            uid=ctx2.user_id,
            channel="gaps",
            ref="2" * 64,
            release=ctx2.release_id,
            backend=ctx2.backend,
            question=mcp_first_gap["user_question"],
            missing=mcp_first_gap["missing_concepts"],
            searched=[mcp_first_gap["searched_scope"]],
        )
        assert web_row_2.item_id == mcp_first["gap_id"]
        web_receipt_id_2 = web_receipt_2.receipt_id

    for item_id, web_rid in ((web_id_1, web_receipt_id_1), (mcp_first["gap_id"], web_receipt_id_2)):
        items = ok(client, h, STATUS, item_id=item_id)["items"]
        assert len(items) == 1
        assert items[0]["source_kind"] == "mcp_gap"
        assert items[0]["receipt_id"] != web_rid
        denied(client, h, STATUS, "FEEDBACK_NOT_FOUND", receipt_id=web_rid)
    assert len(ok(client, h, STATUS)["items"]) == 2


def test_m20_live_revocation_and_archive(kb):
    from datetime import timedelta

    from semantica_agent.modules.iam.usecases import _utc_now
    from semantica_agent.modules.workspace.models import McpServiceAccount

    client, settings = kb
    policy(client)
    peer = member(client, settings)
    auth, sa = account(client, contributions=True)
    revoked = initialize(client, auth)
    exp_auth, exp_sa = account(client, "expired", contributions=True)
    expired = initialize(client, exp_auth)
    active = initialize(client, account(client, "active", contributions=True)[0])
    assert client.delete(ACCOUNTS + "/" + sa).is_success
    with Session(client.app.state.engine) as db, db.begin():
        db.get(McpServiceAccount, exp_sa).expires_at = _utc_now() - timedelta(seconds=1)
    assert client.put(
        "/api/v1/projects/proj_kb/members", json=dict(expected_version=2, members=[])
    ).is_success

    def blocked(h, status):
        for name, args in ((STATUS, {}), (CORR, CORRECTION), (SUPP, SUPPLEMENT)):
            assert (
                rpc(client, h, "tools/call", dict(name=name, arguments=args)).status_code == status
            )

    blocked(revoked, 401)
    blocked(expired, 401)
    blocked(peer, 403)
    assert client.patch("/api/v1/projects/proj_kb", json=dict(status="archived")).is_success
    blocked(active, 403)


def test_m21_gap_stays_terminal_except_receipts(published):
    client, h = published
    gap = ok(client, h, "report_knowledge_gap", **GAP)
    assert set(gap) == {"gap_id", "channel", "status", "auto_draft_triggered", "user_facing_notice"}
    before = snapshot(client, h)
    (item,) = ok(client, h, STATUS, item_id=gap["gap_id"])["items"]
    assert item["source_kind"] == "mcp_gap"
    assert item["investigation_status"] == gap["status"] == "pending_triage"
    replay = ok(client, h, "report_knowledge_gap", **GAP)
    assert replay["gap_id"] == gap["gap_id"] and not replay["auto_draft_triggered"]
    denied(client, h, SUPP, "MCP_SESSION_CHANGED", **SUPPLEMENT)
    assert snapshot(client, h) == before


@pytest.mark.parametrize("race", ["search", "close", "submit", "disable", "revoke"])
def test_m22_waiting_writer_rechecks_live_context(published, monkeypatch, race):
    client, h = published
    entered, resume = Event(), Event()
    gateway = rate_limit.gateway

    def pause(*args, **kwargs):
        gateway(*args, **kwargs)
        if not entered.is_set():
            entered.set()
            assert resume.wait(20)

    monkeypatch.setattr(rate_limit, "gateway", pause)
    with ThreadPoolExecutor(1) as pool:
        pending = pool.submit(call, client, h, SUPP, **SUPPLEMENT)
        try:
            assert entered.wait(20)
            if race == "search":
                ok(client, h, "search_knowledge", query="重新检索")
            elif race == "close":
                assert client.delete(URL, headers=h).is_success
            elif race == "revoke":
                with Session(client.app.state.engine) as db:
                    sa_id = db.scalar(select(McpSession.sa_id))
                assert client.delete(ACCOUNTS + "/" + sa_id).is_success
            elif race == "disable":
                policy(client, False)
            else:
                ok(client, h, SUPP, **SUPPLEMENT)
        finally:
            resume.set()
        result = pending.result()
    code = "MCP_CONTRIBUTIONS_DISABLED" if race in ("disable", "revoke") else "MCP_SESSION_CHANGED"
    assert result["isError"] and code in str(result), result
    with Session(client.app.state.engine) as db:
        expected = 1 if race == "submit" else 0
        assert len(db.scalars(select(Mention)).all()) == expected
        assert (
            len(db.scalars(select(BackgroundJob).filter_by(kind="feedback.draft")).all())
            == expected
        )


def test_external_guidance_for_clients_reading_initialize_or_only_tool_descriptions(kb):
    client, _ = kb
    policy(client)
    headers, _ = account(client, contributions=True)
    result = rpc(
        client,
        headers,
        "initialize",
        dict(
            protocolVersion="2025-11-25", capabilities={}, clientInfo=dict(name="cli", version="1")
        ),
    ).json()["result"]
    for key in (CORR, SUPP, STATUS, "report_knowledge_gap", "脱敏", "确认", "search_knowledge"):
        assert key in result.get("instructions", "")
    headers = initialize(client, headers)
    tools = {t["name"]: t for t in rpc(client, headers, "tools/list").json()["result"]["tools"]}
    for name, terms in (
        (
            CORR,
            (
                "search_knowledge",
                "target_entity_ref",
                "原回答",
                "question",
                "reason",
                "expected_definition",
                "scope_context",
                "确认",
                "脱敏",
                "receipt_id",
            ),
        ),
        (SUPP, ("search_knowledge", "查重", "candidate_b_tables", "确认", "脱敏", "receipt_id")),
        (
            "report_knowledge_gap",
            (
                "user_question",
                "missing_concepts",
                "searched_scope",
                "确认",
                "脱敏",
                "gap_id",
                "停止",
                "执行",
            ),
        ),
        (STATUS, ("本人", "receipt_id", "item_id", "gap_id", "topic_updated", "adopted_effective")),
    ):
        for term in terms:
            assert term in tools[name]["description"]
    for name in (CORR, SUPP):
        props = tools[name]["inputSchema"]["properties"]
        assert "用户" in props["expected_definition"]["description"]
        assert "适用" in props["scope_context"]["description"]


def test_completed_interaction_requires_independent_dual_grant_and_consent(kb):
    from semantica_agent.core.envelope import utc_now
    from semantica_agent.modules.distillation.interaction_traces import InteractionTrace

    client, _ = kb
    name = "submit_completed_interaction"
    plain = initialize(client, account(client, contributions=True)[0])
    uploader = initialize(client, account(client, "uploader", upload=True)[0])
    body = dict(
        client_turn_id="local-3",
        version=1,
        complete=True,
        consent=True,
        completed_at=utc_now().isoformat(),
        question="订单数如何统计？",
        answer="按订单号去重。",
        sql_attempts=[],
    )

    def listed(headers):
        return {t["name"]: t for t in rpc(client, headers, "tools/list").json()["result"]["tools"]}

    policy(client, allow_interaction_upload=False)
    for h in (plain, uploader):
        assert name not in listed(h)
        denied(client, h, name, "MCP_UPLOAD_DISABLED", **body)
    policy(client, enabled=False, allow_interaction_upload=True)
    assert name not in listed(plain) and CORR not in listed(uploader)
    denied(client, plain, name, "MCP_UPLOAD_DISABLED", **body)
    assert listed(uploader)[name] == json.loads(
        CONTRACT.split("#### 工具 14：")[1].split("```json")[1].split("```")[0]
    )
    for invalid in (
        dict(consent=False),
        dict(consent=1),
        dict(project_id=PID),
        dict(user_id="other"),
        dict(sql_attempts=[dict(sql="SELECT 1", status="executed", rows=["sensitive"])]),
    ):
        denied(client, uploader, name, "INVALID_TOOL_ARGUMENTS", **dict(body, **invalid))
    denied(
        client,
        uploader,
        name,
        "INVALID_TOOL_ARGUMENTS",
        **{k: v for k, v in body.items() if k != "consent"},
    )
    with Session(client.app.state.engine) as db:
        assert db.scalar(select(InteractionTrace)) is None
    before = snapshot(client, uploader)
    first = ok(client, uploader, name, **body)
    assert (
        set(first) == {"trace_id", "complete", "duplicate"}
        and first["complete"]
        and not first["duplicate"]
    )
    assert ok(client, uploader, name, **body) == dict(first, duplicate=True)
    denied(client, uploader, name, "TRACE_VERSION_CONFLICT", **dict(body, answer="另一口径"))
    changed = ok(client, uploader, name, **dict(body, version=2, answer="按订单号去重。" * 3500))
    assert changed["trace_id"] != first["trace_id"] and changed["complete"]
    assert snapshot(client, uploader) == before
    assert rpc(client, uploader, "ping", {"data": "x" * 65536}).status_code == 413
    policy(client, allow_interaction_upload=False)
    assert name not in listed(uploader)
    denied(client, uploader, name, "MCP_UPLOAD_DISABLED", **body)
