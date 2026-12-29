"""WT-14B public resolution, review and personal receipt contracts."""

from sqlalchemy import select, text
from sqlalchemy.orm import Session
from test_chat_runs import BODY, events, setup
from test_chat_sessions import chat as chat
from test_chat_sessions import data
from test_document_snapshots import kb as kb
from test_feedback import ROOT
from test_investigation import worker as worker
from test_postgres_projects import evolution_pg as evolution_pg
from test_postgres_projects import pg as pg
from test_project_pg import BASE, PAYLOAD
from test_semantic_patch_compiler import ONTOLOGY, PROFIT, SALES, TOPIC
from test_semantic_patch_compiler import baseline as baseline
from test_zone_c_git_commit import ITEMS
from test_zone_c_git_commit import manual_revision as manual_revision

from semantica_agent.modules.distillation.evolution import clustering, inbox
from semantica_agent.modules.distillation.evolution.resolution import TargetResolution


def test_secondary_target_search_and_delivery_permissions(chat, monkeypatch):
    from test_bc1_distill_inbox_perf import _seed_case_and_proposal

    from semantica_agent.modules.distillation.models import DistillationProposal
    from semantica_agent.modules.iam.usecases import _utc_now
    from semantica_agent.modules.jobs.models import BackgroundJob
    from semantica_agent.modules.projects.models import Project

    client, _, _ = setup(chat)
    engine = client.app.state.engine
    pid = "kb_gamma"
    with Session(engine) as db, db.begin():
        owner = db.get(Project, pid).created_by
        first, key = _seed_case_and_proposal(
            db,
            pid=pid,
            owner=owner,
            idx=1,
            state="APPROVED",
            proposal_status="approved",
            target_ref="metric:air__primary",
        )
        second, _ = _seed_case_and_proposal(
            db,
            pid=pid,
            owner=owner,
            idx=2,
            state="APPROVED",
            proposal_status=None,
            target_ref="metric:air__secondary",
        )
        db.get(clustering.Case, second).active_proposal_id = key
        db.get(DistillationProposal, key).commit_status = "failed"
    url = ROOT + "/inbox"
    (item,) = data(client.get(url, params={"keyword": "air__secondary"}))["items"]
    assert item["case_id"] == first and item["case_ids"] == [first, second]
    assert "_search_targets" not in item
    permissions = ["distill:manage"]
    monkeypatch.setattr(inbox, "get_project_effective_permissions", lambda *_: permissions)

    def action(permission):
        permissions[:] = ["distill:manage", permission]
        return data(client.get(url))["items"][0]["next_action"]

    assert action("builds:manage") == "wait_system"
    assert action("knowledge:assets") == "recover_commit"
    with Session(engine) as db, db.begin():
        db.add(
            BackgroundJob(
                job_id="failed",
                project_id=pid,
                kind="s07_build",
                state="failed",
                user_id=owner,
                input_version="1",
                dedupe_key=key,
                payload_json="{}",
                created_at=_utc_now(),
                updated_at=_utc_now(),
            )
        )
        db.flush()
        proposal = db.get(DistillationProposal, key)
        proposal.commit_status = "committed"
        proposal.build_job_id = "failed"
    assert action("knowledge:assets") == "wait_system"
    assert action("builds:manage") == "recover_build"


def test_fixed_release_identity_and_owner(baseline):
    docs = {path: f.structured_doc for path, f in baseline.items()}
    resolver = TargetResolution(
        docs, [dict(domain_key="航空", ontology_file_path=ONTOLOGY, owner_user_id="alice")]
    )
    assert resolver.resolve(ref=PROFIT).owner_user_id == "alice"
    for key, value in [
        ("scope", "航空"),
        ("grain", "天"),
        ("effective_from", "2025-01-01"),
        ("effective_to", "2026-01-01"),
        ("window", "月"),
        ("filters", ["active"]),
    ]:
        result = resolver.resolve(ref=PROFIT, **{key: value})
        assert result.disposition == "conflicted" and key in result.conflict_fields
    assert (
        resolver.resolve(
            domain_key="航空", model="air", dataset="sales", metric="net_sales_amt"
        ).disposition
        != "equivalent"
    )
    assert resolver.resolve(ref=PROFIT).disposition == "exact"
    assert resolver.resolve(ref="metric:air__missing").disposition == "blocked"
    assert resolver.resolve(domain_key="航空", name="机票成本").disposition == "new_asset"
    assert resolver.resolve(domain_key="其他", name="机票成本").disposition == "unassigned"
    assert resolver.resolve(domain_key="航空", name="利 润！").target_ref == PROFIT
    mismatch = resolver.resolve(ref=PROFIT, unit="美元", formula="含税收入")
    assert mismatch.disposition == "conflicted" and mismatch.conflict_fields == ["formula", "unit"]
    assert (
        resolver.resolve(model="air", dataset="sales", metric="NET SALES AMT").target_ref == SALES
    )
    assert (
        resolver.resolve(
            table="hive.air_dw.dws_air_ticket_sales_1d", column="net_sales_amt"
        ).target_ref
        == "field:air.sales.net_amount"
    )
    assert (
        resolver.resolve(
            concept_ref="concept:air__main_carrier", dataset="air.sales", role="default"
        ).target_ref
        == "binding:air__sales_main"
    )
    assert (
        resolver.resolve(file_path=TOPIC, section_anchor="p1").target_ref == "knowledge:air__sales"
    )
    assert resolver.resolve(file_path=TOPIC, section_anchor="p999").disposition == "unassigned"
    assert (
        resolver.resolve(
            ref=PROFIT, effective_from="2025-01-02", effective_to="2025-01-01"
        ).disposition
        == "blocked"
    )


def test_budget_denied_registration_is_durable_but_never_enqueued(chat):
    from semantica_agent.modules.distillation.evolution_models import ProjectEvolutionPolicy
    from semantica_agent.modules.jobs.models import BackgroundJob
    from semantica_agent.modules.jobs.usecases import ACTIVE_STATES

    client, _, path = setup(chat)
    engine = client.app.state.engine
    mid = events(client.post(path + "/messages", json=BODY))[0]["message_id"]
    with Session(engine) as db, db.begin():
        db.merge(ProjectEvolutionPolicy(project_id="kb_gamma", daily_llm_call_budget=0))
    payload = dict(message_id=mid, reason="需要修正", expected_definition="不含退票")
    receipt = data(client.post(path + "/corrections", json=payload))
    assert receipt["registration_kind"] == "created" and not receipt["auto_draft_triggered"]
    assert (
        data(client.get(path + "/corrections"))["items"][0]["receipt_id"] == receipt["receipt_id"]
    )
    with Session(engine) as db:
        assert not db.scalar(
            select(BackgroundJob)
            .filter_by(dedupe_key=receipt["item_id"])
            .where(BackgroundJob.state.in_(ACTIVE_STATES))
        )


def test_revoke_cli_and_preserve_immutable_revision_sources(manual_revision):
    import pytest

    from semantica_agent.core.errors import AppError
    from semantica_agent.modules.distillation.evolution_models import CliEvolutionClue
    from semantica_agent.modules.distillation.models import DistillationProposal
    from semantica_agent.modules.iam.usecases import _utc_now

    client, _, draft = manual_revision
    proposal = draft["proposal_id"]
    path = ITEMS + "/" + proposal
    engine = client.app.state.engine
    with Session(engine) as db, db.begin():
        row = db.get(DistillationProposal, proposal)
        uid = row.created_by_user_id
        pid = row.project_id
        clustering.authorize(db, pid, uid, write=True)
        clue = CliEvolutionClue(
            clue_id="clue",
            project_id=pid,
            user_id=uid,
            mcp_session_hash="hash",
            turn_id="turn",
            question_redacted="订单",
            created_at=_utc_now(),
        )
        db.add(clue)
        db.flush()
        params = dict(
            project_id=pid,
            actor_user_id=uid,
            proposal_id=proposal,
            revision=1,
            sources=[
                dict(
                    source_channel="cli",
                    source_id="clue",
                    source_version="v1",
                    consent_version=1,
                    evidence_role="USAGE_HINT",
                    required=True,
                )
            ],
        )
        clustering.freeze_revision_sources(db, **params)
        with pytest.raises(AppError):
            clustering.freeze_revision_sources(db, **params)
        clue.state = "REVOKED"
        clue.consent_version += 1
    assert data(client.get(path + "/revisions/1"))["revision_sources"][0]["consent_version"] == 1
    refused = client.patch(
        path + "/draft",
        json=dict(
            expected_revision=1, resolution_ops=[dict(op="record_rationale", rationale="已核对")]
        ),
    )
    assert refused.status_code == 409 and refused.json()["code"] == "SOURCE_REVOKED"


def test_resolution_never_invents_unassigned_files(worker):
    result = worker.run()
    assert "draft_" not in result.proposal.files[0].file_path
    worker.items[0]["mentions"][0].pop("business_domain")
    result = worker.run()
    assert not result.proposal.files
    assert "unassigned" in result.proposal.pending_items[0].description


def test_inbox_proposal_title_safety_and_length(manual_revision):
    import base64
    import zlib

    client, _, draft = manual_revision
    url = ITEMS.removesuffix("/items") + "/inbox"
    for title, expected in [
        ("  修订\n  出票方航司  ", "修订 出票方航司"),
        ("航" * 96, "航" * 96),
        ("航" * 97, "航" * 95 + "…"),
        ("航" * 97 + " token=example", "待审提案"),
        ("a" * 16 + "\n" + "b" * 16, "待审提案"),
        ("[已脱敏]", "待审提案"),
    ]:
        with Session(client.app.state.engine) as db, db.begin():
            db.get(inbox.Proposal, draft["proposal_id"]).title = title
        page = data(client.get(url))
        rows = page["items"]
        row = next(r for r in rows if r["proposal_id"] == draft["proposal_id"])
        assert row["title"] == expected
        # Snapshot token must never carry business titles or secrets.
        tok = page["snapshot_id"]
        raw = base64.b64decode(tok + "=" * (-len(tok) % 4), altchars=b"-_", validate=True)
        decoded = zlib.decompress(raw[32:]).decode()
        assert "出票方航司" not in decoded and "token=example" not in decoded


def test_inbox_title_fallback_chain_target_cap_and_page_capacity(chat):
    import base64
    import zlib

    from semantica_agent.modules.iam.usecases import _utc_now
    from semantica_agent.modules.projects.models import Project

    client, _, path = setup(chat)
    engine = client.app.state.engine
    pid = "kb_gamma"
    mid = events(client.post(path + "/messages", json=BODY))[0]["message_id"]
    url = path + "/corrections"
    payload = dict(message_id=mid, reason="核对口径", expected_definition="排除退票")
    data(client.post(url, json=payload))
    data(client.post(url, json=dict(payload, expected_definition="包含退票")))
    now = _utc_now()
    with Session(engine) as db, db.begin():
        signals = list(
            db.scalars(
                select(clustering.Signal).order_by(
                    clustering.Signal.created_at, clustering.Signal.signal_id
                )
            )
        )
        assert len(signals) == 2
        # Tie-break equal created_at deterministically by signal_id, skipping redacted summary.
        signals[0].created_at = signals[1].created_at = now
        signals[0].redacted_summary = "a" * 16 + "\n" + "b" * 16
    page = data(client.get(ROOT + "/inbox"))
    (row,) = page["items"]
    case_detail = data(client.get(ROOT + "/cases/" + row["case_id"]))
    assert row["title"] == case_detail["title"] == "包含退票"
    assert "[已脱敏]" not in row["title"]
    tok = page["snapshot_id"]
    raw = base64.b64decode(tok + "=" * (-len(tok) % 4), altchars=b"-_", validate=True)
    decoded = zlib.decompress(raw[32:]).decode()
    assert "包含退票" not in decoded and "排除退票" not in decoded

    # All summaries unsafe + long target_ref (>96 chars) -> title capped <=96, target_ref intact.
    long_ref = "metric:air__" + "x" * 108
    assert len(long_ref) == 120
    with Session(engine) as db, db.begin():
        case_obj = db.get(clustering.Case, row["case_id"])
        case_obj.target_ref = long_ref
        for s in db.scalars(select(clustering.Signal)):
            s.redacted_summary = "   "
        owner = db.get(Project, pid).created_by
        # Rejected proposal attached to non-closed case must not diverge /inbox vs /cases/{id}.
        rejected = inbox.Proposal(
            proposal_id="prop_rej_1",
            project_id=pid,
            source="manual",
            status="rejected",
            current_revision=1,
            title="已驳回提案标题",
            summary="",
            evidence_fingerprint="fp_rej_1",
            created_by_user_id=owner,
            created_by_username="admin",
            created_at=now,
            updated_at=now,
        )
        db.add(rejected)
        db.flush()
        case_obj.active_proposal_id = "prop_rej_1"
    page2 = data(client.get(ROOT + "/inbox"))
    (row2,) = page2["items"]
    detail2 = data(client.get(ROOT + "/cases/" + row["case_id"]))
    assert row2["target_ref"] == long_ref
    assert row2["title"] == detail2["title"] == long_ref[:95] + "…"
    assert len(row2["title"]) == 96

    # Unsafe active proposal title must fall back to safe signal summary before target_ref.
    with Session(engine) as db, db.begin():
        signals = list(
            db.scalars(
                select(clustering.Signal).order_by(
                    clustering.Signal.created_at, clustering.Signal.signal_id
                )
            )
        )
        signals[1].redacted_summary = "按出票时间统计"
        unsafe_prop = inbox.Proposal(
            proposal_id="prop_unsafe_title",
            project_id=pid,
            source="correction",
            status="pending_review",
            current_revision=1,
            title="token=should_fallback_to_summary",
            summary="",
            evidence_fingerprint="fp_unsafe_1",
            created_by_user_id=owner,
            created_by_username="admin",
            created_at=now,
            updated_at=now,
        )
        db.add(unsafe_prop)
        db.flush()
        db.get(clustering.Case, row["case_id"]).active_proposal_id = "prop_unsafe_title"
    page3 = data(client.get(ROOT + "/inbox"))
    (row3,) = page3["items"]
    detail3 = data(client.get(ROOT + "/cases/" + row["case_id"]))
    assert row3["title"] == detail3["title"] == "按出票时间统计"

    # 100 unique 96-char Chinese proposal titles with page_size=100 must stay far under MAX_TOKEN.
    with Session(engine) as db, db.begin():
        owner = db.get(Project, pid).created_by
        for idx in range(100):
            base_char = chr(0x4E00 + idx)
            unique_title = f"指标口径修订{idx:03d}" + base_char * 87
            assert len(unique_title) == 96
            db.add(
                inbox.Proposal(
                    proposal_id=f"prop_cap_{idx:03d}",
                    project_id=pid,
                    source="manual",
                    status="pending_review",
                    current_revision=1,
                    title=unique_title,
                    summary="",
                    evidence_fingerprint=f"fp_cap_{idx:03d}",
                    created_by_user_id=owner,
                    created_by_username="admin",
                    created_at=now,
                    updated_at=now,
                )
            )
    full_page = client.get(ROOT + "/inbox", params=dict(source="manual", page_size=100))
    assert full_page.status_code == 200
    full_data = data(full_page)
    assert len(full_data["items"]) == 100
    assert len(full_data["snapshot_id"]) < 4096
    assert any(r["title"].startswith("指标口径修订099") for r in full_data["items"])
    full_tok = full_data["snapshot_id"]
    full_raw = base64.b64decode(
        full_tok + "=" * (-len(full_tok) % 4), altchars=b"-_", validate=True
    )
    assert "指标口径修订" not in zlib.decompress(full_raw[32:]).decode()

    with Session(engine) as db, db.begin():
        for idx in range(401):
            db.add(
                inbox.Proposal(
                    proposal_id=f"extra_{idx}",
                    project_id=pid,
                    source="manual",
                    status="pending_review",
                    current_revision=1,
                    title="指标口径修订",
                    summary="",
                    evidence_fingerprint=f"extra_{idx}",
                    created_by_user_id=owner,
                    created_by_username="admin",
                    created_at=now,
                    updated_at=now,
                )
            )
    params = dict(source="manual", keyword="指标口径修订", page_size=100)
    capped = data(client.get(ROOT + "/inbox", params=params))
    assert capped["truncated"] and capped["matched_total"] == 501
    assert capped["total"] == capped["snapshot_total"] == 500
    params.update(page=2, snapshot_id=capped["snapshot_id"])
    assert data(client.get(ROOT + "/inbox", params=params))["matched_total"] == 501


def test_personal_inbox_snapshot_and_generation(chat, monkeypatch):
    client, _, path = setup(chat)
    mid = events(client.post(path + "/messages", json=BODY))[0]["message_id"]
    url = path + "/corrections"
    payload = dict(message_id=mid, reason="漏掉退票", expected_definition="排除退票")
    receipt = data(client.post(url, json=payload))
    assert receipt["auto_draft_triggered"]
    assert data(client.post(url, json=payload))["registration_kind"] == "replayed"
    second = data(client.post(url, json=dict(payload, expected_definition="包含退票")))
    assert not second["auto_draft_triggered"] and second["registration_kind"] == "merged"
    assert data(client.get(url, params={"message_ids": "other"}))["items"] == []
    mine = data(client.get(url, params={"message_ids": mid}))["items"]
    assert len(mine) == 2 and mine[0]["status"] == "submitted"
    clock = [10]
    monkeypatch.setattr(inbox, "time", lambda: clock[0])
    page = data(client.get(ROOT + "/inbox"))
    (row,) = page["items"]
    assert row["has_conflict"] and row["unique_reporters"] == 1
    assert row["proposal_id"] is None and "包含退票" not in str(page)
    case = ROOT + "/cases/" + row["case_id"]
    detail = data(client.get(case))
    assert row["title"] == detail["title"] == "排除退票"
    assert len(detail["claim_groups"]) == 2
    action = dict(
        action="close_duplicate", expected_generation=row["generation"], reason="已有同类事项"
    )
    assert data(client.post(case + "/action", json=action))["status"] == "CLOSED"
    assert client.post(case + "/action", json=action).status_code == 409
    assert data(client.get(ROOT + "/inbox"))["total"] == 0
    token = page["snapshot_id"]
    from sqlalchemy import create_engine

    original = client.app.state.engine
    worker_engine = create_engine(original.url)
    try:
        client.app.state.engine = worker_engine
        assert data(client.get(ROOT + "/inbox", params=dict(snapshot_id=token)))["items"] == [row]
    finally:
        client.app.state.engine = original
        worker_engine.dispose()
    assert (
        client.get(ROOT + "/inbox", params=dict(snapshot_id=token, page_size=2)).status_code == 409
    )
    assert client.get(ROOT + "/inbox", params=dict(snapshot_id=token + "x")).status_code == 409
    clock[0] += 300
    expired = client.get(ROOT + "/inbox", params=dict(snapshot_id=token))
    assert expired.status_code == 409 and expired.json()["code"] == "INBOX_SNAPSHOT_EXPIRED"
    assert {r["status"] for r in data(client.get(url))["items"]} == {"not_adopted"}


def test_resolution_ops_preserve_quarantine_and_facts(manual_revision):
    client, _, first = manual_revision
    path = ITEMS + "/" + first["proposal_id"]
    pending = [
        dict(item_id="q", description="隔离", status="QUARANTINED"),
        dict(item_id="j", description="JOIN 证明", target_ref="join:air__orders"),
        dict(item_id="p", description="核对"),
    ]
    conflict = dict(
        conflict_id="c",
        side_a=dict(source_ref="a", claim="含税"),
        side_b=dict(source_ref="b", claim="不含税"),
    )
    draft = data(
        client.patch(
            path + "/draft",
            json=dict(expected_revision=1, pending_items=pending, conflicts=[conflict]),
        )
    )
    op = dict(op="resolve_pending", item_id="p", resolution_note="原文已核对")

    def patch(ops, **extra):
        return client.patch(
            path + "/draft", json=dict(expected_revision=2, resolution_ops=ops, **extra)
        )

    assert patch([dict(op, item_id="q")]).status_code == 409
    assert patch([op], conflicts=[]).status_code in (400, 422)
    files = [
        {key: f[key] for key in ("file_path", "operation", "yaml_content")} for f in draft["files"]
    ]
    for operation in [
        op,
        dict(
            op="resolve_conflict", conflict_id="c", chosen_side="a", resolution_rationale="按原文"
        ),
        dict(op="select_candidate", item_id="p", candidate_id="a"),
        dict(op="verify_correction", conclusion="accepted", source_refs=["a"]),
        dict(op="record_rationale", rationale="已核实"),
    ]:
        assert patch([operation], files=files).status_code == 422
    assert draft["semantic_diff_status"] == "ready"
    assert draft["impact_summary"]["semantic_diff_facts"] == draft["semantic_diff_facts"]
    assert patch([dict(op, required=False)]).status_code == 422
    assert patch([dict(op, op="remove")]).status_code == 422
    assert patch([dict(op, item_id="j")]).status_code == 409
    assert patch(
        [dict(op="select_candidate", item_id="fake", candidate_id="invented")]
    ).status_code in (400, 422)
    saved = data(
        patch(
            [
                op,
                dict(
                    op="resolve_conflict",
                    conflict_id="c",
                    chosen_side="side_b",
                    resolution_rationale="以不含税为准",
                ),
                dict(op="record_rationale", rationale="业务核对"),
            ]
        )
    )
    assert [p["status"] for p in saved["pending_items"]] == [
        "QUARANTINED",
        "UNRESOLVED",
        "RESOLVED",
    ]
    assert (
        saved["conflicts"][0]["chosen_side"] == "side_b"
        and saved["conflicts"][0]["side_a"]["claim"] == "含税"
    )
    assert saved["semantic_diffs"] and saved["semantic_diff_facts"]["items"]
    assert (
        data(client.get(path + "/revisions/2"))["semantic_diff_facts"]
        == draft["semantic_diff_facts"]
    )


def test_e2e_opposing_receipts_only_selected_claim_becomes_effective(chat, monkeypatch):
    from test_agent_runners_and_probes import _seed_user
    from test_build_incremental import execute
    from test_chat_sessions import API, KB
    from test_personal_model_pool import KEY, PERSONAL_LITELLM_SECRET, SYNC

    from semantica_agent.modules.builds.events import drain
    from semantica_agent.modules.distillation import investigation
    from semantica_agent.modules.distillation.feedback import Feedback
    from semantica_agent.modules.distillation.native_plan import native_concept
    from semantica_agent.modules.distillation.usecases import (
        CreateProposalRequest,
        EvidenceAnchorInput,
    )
    from semantica_agent.modules.documents.models import ZoneADocumentVersion

    client, _, path = setup(chat)
    engine = client.app.state.engine
    peer = _seed_user(chat[1], user_id="peer", username="peer", role_id="user")
    assert client.put(
        "/api/v1/projects/kb_gamma/members",
        json=dict(expected_version=1, members=[dict(user_id="peer", role_id="user")]),
    ).is_success
    assert client.get(ROOT + "/inbox", headers=peer).status_code == 403
    assert client.put(KEY, json={"api_key": PERSONAL_LITELLM_SECRET}, headers=peer).is_success
    assert client.post(SYNC, headers=peer).is_success
    other = API + "/" + data(client.post(API, json=KB, headers=peer))["session_id"]

    def submit(session, headers, claim):
        message = events(client.post(session + "/messages", json=BODY, headers=headers))[0]
        return data(
            client.post(
                session + "/corrections",
                headers=headers,
                json=dict(
                    message_id=message["message_id"], reason="核对退票", expected_definition=claim
                ),
            )
        )

    b = submit(other, peer, "包含退票")
    a = submit(path, None, "排除退票")
    assert a["item_id"] == b["item_id"] and not a["auto_draft_triggered"]
    assert client.get(path + "/corrections", headers=peer).status_code == 404
    with Session(engine) as db:
        version = db.scalar(select(ZoneADocumentVersion).filter_by(project_id="kb_gamma"))
        anchor = EvidenceAnchorInput(
            source_type="zone_a",
            doc_id=version.doc_id,
            version_id=version.version_id,
            target_ref="orders.md",
            excerpt="初版",
        )
        job = db.get(Feedback, a["item_id"]).job_id
        case = db.scalar(select(clustering.Case))
        key = case.case_id
        uid = db.scalar(
            select(clustering.Signal.actor_user_id).filter_by(source_ref=a["receipt_id"])
        )
    with Session(engine) as db, db.begin():
        for channel in ("coldstart", "gaps"):
            clustering.register_signal(
                db,
                project_id="kb_gamma",
                actor_user_id=uid,
                source_id=channel,
                channel=channel,
                item_id=a["item_id"],
            )
    assert client.get(ROOT + "/cases/" + key, headers=peer).status_code == 403
    assert (
        client.post(
            ROOT + "/cases/" + key + "/action",
            headers=peer,
            json=dict(action="defer", expected_generation=1),
        ).status_code
        == 403
    )
    concept = native_concept("Order", "concept:air__order", "有效订单", "排除退票")
    draft = CreateProposalRequest(
        source="correction",
        title="新订单口径",
        evidence_items=[anchor],
        evidence_refs=[a["item_id"]],
        files=[
            dict(
                file_path="ontology/air.ontology.yaml",
                operation="create",
                structured_doc=dict(version="0.3.0.dev0", name="air", ontology=[concept]),
            )
        ],
    )
    monkeypatch.setattr(
        investigation,
        "investigate",
        lambda *args, **kwargs: investigation.InvestigationResult(
            "RESOLVED", proposal=draft, evidence=[anchor]
        ),
    )
    execute(client, job)
    with Session(engine) as db:
        proposal = ROOT + "/items/" + db.get(Feedback, a["item_id"]).details["proposal_id"]

    def verify(*refs):
        return client.patch(
            proposal + "/draft",
            json=dict(
                expected_revision=1,
                resolution_ops=[
                    dict(op="verify_correction", conclusion="accepted", source_refs=list(refs))
                ],
            ),
        )

    assert verify(a["receipt_id"], b["receipt_id"]).status_code == 409
    saved = data(verify(a["receipt_id"]))
    assert {s["revision"] for s in saved["revision_sources"]} == {2}
    initial = data(client.get(proposal + "/revisions/1"))
    assert {s["source_channel"] for s in initial["revision_sources"]} == {"zone_a", "correction"}
    detail = data(client.get(ROOT + "/cases/" + key))
    assert len(detail["claim_groups"]) == 2 and detail["signal_count"] == 4
    page = data(client.get(ROOT + "/inbox"))
    assert page["outstanding_total"] == 1
    (row,) = page["items"]
    assert row["title"] == detail["title"] == "新订单口径"
    approved = data(
        client.post(
            proposal + "/decide",
            json=dict(
                action="approve",
                expected_revision=2,
                expected_manifest_sha256=saved["manifest_sha256"],
                expected_evidence_sha256=saved["evidence_sha256"],
                disclosure="confirmed",
            ),
        )
    )
    assert data(client.get(path + "/corrections"))["items"][0]["status"] == "in_review"
    execute(client, approved["commit_job_id"])
    drain(engine, chat[1])
    from semantica_agent.modules.builds.dispatch import dispatch
    from semantica_agent.modules.builds.models import CurrentRelease
    from semantica_agent.modules.distillation.feedback import Mention

    execute(client, data(client.get(proposal))["build_job_id"])
    query = select(Mention).filter_by(receipt_id=a["receipt_id"])
    with Session(engine) as db, db.begin():
        release = db.get(CurrentRelease, "kb_gamma").release_id
        accepted = db.scalar(query)
        assert accepted.adopted_release_id == release
        # Simulate a committed pointer followed by a missed runtime transaction.
        accepted.adopted_release_id = None
    monkeypatch.setattr(
        "semantica_agent.modules.builds.dispatch.dispatch_job_via_celery", lambda *_: None
    )
    for _ in range(2):
        dispatch(engine, chat[1])
        with Session(engine) as db:
            assert db.scalar(query).adopted_release_id == release
            rejected = db.scalar(select(Mention).filter_by(receipt_id=b["receipt_id"]))
            assert rejected.adopted_release_id is None
    (mine,) = data(client.get(path + "/corrections"))["items"]
    (theirs,) = data(client.get(other + "/corrections", headers=peer))["items"]
    assert (
        mine["adoption"] == "accepted"
        and mine["status"] == "adopted_effective"
        and mine["adopted_release_id"]
    )
    assert (
        theirs["adoption"] == "rejected"
        and theirs["status"] == "not_adopted"
        and not theirs["adopted_release_id"]
    )
    assert "proposal_id" not in mine and b["receipt_id"] not in str(mine)
    with Session(engine) as db:
        assert (
            db.scalar(select(Mention.adopted_release_id).filter_by(receipt_id=a["receipt_id"]))
            == mine["adopted_release_id"]
        )


def test_no_proposal_actions_and_rejection_memory(chat):
    import pytest

    from semantica_agent.core.errors import AppError
    from semantica_agent.modules.distillation.evolution_models import DomainAssignment
    from semantica_agent.modules.iam.usecases import _utc_now
    from semantica_agent.modules.projects.models import Project

    client, _, _ = setup(chat)
    engine = client.app.state.engine
    pid = "kb_gamma"
    with Session(engine) as db, db.begin():
        owner = db.get(Project, pid).created_by
        clustering.authorize(db, pid, owner, write=True)
        db.add(
            DomainAssignment(
                project_id=pid, domain_key="air", ontology_file_path=ONTOLOGY, updated_at=_utc_now()
            )
        )

    def register(source, ref, **kwargs):
        with Session(engine) as db, db.begin():
            case = clustering.register_signal(
                db,
                project_id=pid,
                actor_user_id=owner,
                source_id=source,
                channel="gaps",
                target_ref=ref,
                **kwargs,
            )
            return case.case_id

    with pytest.raises(AppError):
        register("fake", SALES, evidence_role="JOIN_PROOF")
    left = register("1", SALES)
    assert register("1", SALES) == left
    right = register("2", PROFIT)
    assert register("3", PROFIT, effective_from="2026-01-01") != right

    def act(key, generation, action, **kwargs):
        return data(
            client.post(
                ROOT + "/cases/" + key + "/action",
                json=dict(action=action, expected_generation=generation, **kwargs),
            )
        )

    first = data(client.get(ROOT + "/inbox", params=dict(page_size=1)))
    assert first["total"] == 3
    assert act(left, 1, "supplement")["status"] == "INVESTIGATING"
    assert (
        act(left, 2, "assign_domain_owner", owner_user_id=owner, domain_key="air")["status"]
        == "OPEN"
    )
    # N1: merge without target_expected_generation must be rejected (422).
    bad_merge = client.post(
        ROOT + "/cases/" + left + "/action",
        json=dict(action="merge", expected_generation=3, target_case_id=right),
    )
    assert bad_merge.status_code == 422
    assert (
        act(left, 3, "merge", target_case_id=right, target_expected_generation=1)["status"]
        == "CLOSED"
    )
    assert data(client.get(ROOT + "/cases/" + right))["signal_count"] == 2
    assert act(right, 2, "defer")["status"] == "DEFERRED"
    assert act(right, 3, "answered_by_existing")["status"] == "CLOSED"
    current = data(
        client.get(
            ROOT + "/inbox", params=dict(page_size=1, page=2, snapshot_id=first["snapshot_id"])
        )
    )
    assert current["total"] == 3 and current["items"] != first["items"]
    replay = register("4", PROFIT)
    assert data(client.get(ROOT + "/cases/" + replay))["disposition"] == "previously_rejected"
    assert data(client.get(ROOT + "/inbox?view=waiting_others"))["total"] == 1


def test_contract_and_legacy_unavailable(manual_revision):
    import json

    import pytest

    from semantica_agent.core.errors import AppError
    from semantica_agent.modules.distillation.models import DistillationRevision
    from semantica_agent.modules.distillation.usecases import verify_review_evidence

    client, _, draft = manual_revision
    paths = client.app.openapi()["paths"]
    for suffix, verb, model in [
        ("inbox", "get", "InboxPageData"),
        ("cases/{case_id}", "get", "CaseDetailData"),
        ("cases/{case_id}/action", "post", "CaseActionResult"),
        ("corrections", "get", "PersonalCorrectionsData"),
    ]:
        path = (
            "/api/v1/chat/sessions/{session_id}/"
            if suffix == "corrections"
            else "/api/v1/distillation/{project_id}/"
        ) + suffix
        schema = paths[path][verb]["responses"]["200"]["content"]["application/json"]["schema"]
        assert model in schema["$ref"]
    with Session(client.app.state.engine) as db, db.begin():
        rev = db.scalar(
            select(DistillationRevision).filter_by(proposal_id=draft["proposal_id"], revision=1)
        )
        impact = json.loads(rev.impact_summary_json)
        impact["semantic_diff_facts"]["risk_policy_version"] = "altered"
        rev.impact_summary_json = json.dumps(impact)
        with pytest.raises(AppError):
            verify_review_evidence(rev)
        rev.impact_summary_json = "{}"
        files = json.loads(rev.files_json)
        files[0]["diff_text"] = "unrecoverable"
        rev.files_json = json.dumps(files)
    old = data(client.get(ITEMS + "/" + draft["proposal_id"] + "/revisions/1"))
    assert old["semantic_diff_status"] == "unavailable" and old["semantic_diff_facts"] == {}


def test_postgres_member_receipt_revocation_and_lock_order(evolution_pg, pg):
    from sqlalchemy import event
    from test_pg_store import _build

    from semantica_agent.modules.builds.models import Build
    from semantica_agent.modules.chat.models import ChatRun, ChatSession
    from semantica_agent.modules.distillation.feedback import Mention
    from semantica_agent.modules.iam.usecases import _utc_now
    from semantica_agent.modules.projects.models import Project, ProjectMember

    client, _, runtime, builder = evolution_pg
    user, uid = pg[3:]
    pid = "engine_member"
    assert client.post(
        BASE, json={**PAYLOAD, "id": pid, "initial_members": [dict(user_id=uid, role_id="user")]}
    ).is_success
    with Session(runtime) as db:
        owner = db.get(Project, pid).created_by
    job, rid, _ = _build((pid, owner, runtime, builder))
    now = _utc_now()
    with Session(runtime) as db, db.begin():
        db.get(Build, job.job_id).release_id = rid
        db.add(
            ChatSession(
                session_id="s1",
                owner_user_id=uid,
                project_id=pid,
                title="测试",
                agent_runner="pi",
                model_id="model",
                updated_at=now,
                lifecycle="active",
            )
        )
        db.flush()
        db.add(
            ChatRun(
                session_id="s1",
                run_id="r1",
                project_id=pid,
                user_id=uid,
                login_session_id="login",
                message_id="m1",
                client_request_id="first",
                fingerprint="abc",
                content="有效订单",
                release_id=rid,
                backend="postgresql",
                agent_runner="pi",
                model_id="model",
                mcp_hash="abc",
                model_hash="abc",
                status="completed",
                created_at=now,
                expires_at=now,
            )
        )
    path = "/api/v1/chat/sessions/s1/corrections"
    locks = []

    def record(conn, cursor, statement, parameters, context, many):
        if "FOR UPDATE" in statement:
            locks.append(statement)

    event.listen(client.app.state.engine, "before_cursor_execute", record)
    try:
        payload = dict(message_id="m1", reason="纠错", expected_definition="排除退票")
        receipt = data(client.post(path, json=payload, headers=user))
        assert (
            data(client.get(path, headers=user))["items"][0]["receipt_id"] == receipt["receipt_id"]
        )
        with Session(runtime) as db, db.begin():
            mention = db.scalar(select(Mention).filter_by(receipt_id=receipt["receipt_id"]))
            mention.receipt_id = None
        legacy = data(client.get(path, headers=user))["items"][0]
        assert (
            data(client.post(path, json=payload, headers=user))["receipt_id"]
            == legacy["receipt_id"]
        )
        list_url = "/api/v1/distillation/" + pid + "/inbox"
        assert data(client.get(list_url))["total"] == 1
        assert "projects" in locks[0] and "chat_sessions" in locks[1]
        locks.clear()
        assert data(client.get(list_url))["total"] == 1 and not locks
    finally:
        event.remove(client.app.state.engine, "before_cursor_execute", record)
    with Session(runtime) as db, db.begin():
        db.delete(db.scalar(select(ProjectMember).filter_by(project_id=pid, user_id=uid)))
    assert client.get(path, headers=user).status_code == 403
    assert client.post(path, headers=user, json=payload).status_code == 403


def test_postgres_scope_and_multichannel_case(evolution_pg, pg):
    client, admin, runtime, _ = evolution_pg
    pid = "engine_left"
    for key in (pid, "engine_right"):
        assert client.post(BASE, json={**PAYLOAD, "id": key}).is_success
    with admin.connect() as db:
        owner = db.scalar(text("select created_by from projects where project_id='engine_left'"))
        assert db.scalar(
            text(
                "select relforcerowsecurity from pg_class where "
                "oid='semantica_evolution.evolution_cases'::regclass"
            )
        )
    with Session(runtime) as db, db.begin():
        for n, channel in enumerate(
            ["correction", "gaps", "coldstart", "conversation", "correction", "correction"]
        ):
            case = clustering.register_signal(
                db,
                project_id=pid,
                actor_user_id=owner,
                channel=channel,
                source_id=str(n),
                target_ref="metric:air__orders",
                reporter=str(n % 2),
                expected_definition="包含退票" if n == 5 else "排除退票",
            )
        assert (
            case.state == "CONFLICTED" and case.signal_count == 6 and case.distinct_user_count == 2
        )
        assert len(list(db.scalars(select(clustering.Case)))) == 1
    with Session(runtime) as db, db.begin():
        assert not db.scalar(select(clustering.Case))
        clustering.authorize(db, "engine_right", owner)
        assert not db.scalar(select(clustering.Case))
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    barrier = Barrier(2)

    def submit(n):
        with Session(runtime) as db, db.begin():
            barrier.wait(timeout=10)
            case = clustering.register_signal(
                db,
                project_id=pid,
                actor_user_id=owner,
                channel="gaps",
                source_id="parallel" + str(n),
                target_ref=PROFIT,
            )
            return case.case_id

    with ThreadPoolExecutor(2) as pool:
        assert len(set(pool.map(submit, [1, 2]))) == 1
    with Session(runtime) as db, db.begin():
        clustering.authorize(db, pid, owner)
        assert db.scalar(select(clustering.Case).filter_by(target_ref=PROFIT)).generation == 2
    for source in ("all", "correction", "gaps", "coldstart"):
        page = data(
            client.get("/api/v1/distillation/" + pid + "/inbox", params=dict(source=source))
        )
        assert page["outstanding_total"] == 2
        assert page["total"] == (2 if source in ("all", "gaps") else 1)
        assert page["non_additive"] and sum(page["by_source"].values()) == 5
        assert len([row for row in page["items"] if row["signal_count"] == 6]) == 1


def test_r2_identity_truncated_diff_corrupt_files_and_reopen_receipts(baseline, manual_revision):
    from semantica_agent.modules.distillation.evolution.resolution import (
        TargetResolution,
        revision_diff,
    )
    from semantica_agent.modules.distillation.models import DistillationRevision
    from semantica_agent.modules.semantics.validator import render_canonical_yaml

    # R2-#6 (B9): explicit ref with unknown domain or mismatched dataset -> conflicted, NOT exact.
    docs = {p: f.structured_doc for p, f in baseline.items()}
    resolver = TargetResolution(docs)
    r_dom = resolver.resolve(ref=SALES, domain_key="未知域")
    assert r_dom.disposition == "conflicted" and "domain_key" in r_dom.conflict_fields
    r_ds = resolver.resolve(ref="concept:air__carrier_code", dataset="other.data")
    assert r_ds.disposition == "conflicted" and "dataset" in r_ds.conflict_fields

    # R2-#4 / R3-#4 (B5): header-only AND hunk-header-only truncated diffs -> unavailable.
    ont = docs[ONTOLOGY]
    for bad_diff in ("--- a\n+++ b\n", "--- a\n+++ b\n@@ -1,3 +1,3 @@\n"):
        truncated = revision_diff(
            [
                dict(
                    file_path=ONTOLOGY,
                    operation="update",
                    content_sha256="0" * 64,
                    structured_doc=ont,
                    yaml_content=render_canonical_yaml(ont),
                    diff_text=bad_diff,
                )
            ],
            {},
        )
        assert truncated["semantic_diff_status"] == "unavailable"

    # R2-#4 (B5): corrupted files_json -> unavailable, NOT empty.
    client, _, draft = manual_revision
    with Session(client.app.state.engine) as db, db.begin():
        rev = db.scalar(
            select(DistillationRevision).filter_by(proposal_id=draft["proposal_id"], revision=1)
        )
        rev.files_json = "{corrupt"
        rev.impact_summary_json = "{}"
    bad_detail = data(client.get(ITEMS + "/" + draft["proposal_id"]))
    assert bad_detail["semantic_diff_status"] == "unavailable"


def test_r2_rejected_resubmit_does_not_poison_project_sync_and_reopen_preserves_release(
    chat, monkeypatch
):
    from sqlalchemy import delete
    from test_agent_runners_and_probes import _seed_user
    from test_build_incremental import execute
    from test_chat_sessions import API, KB
    from test_personal_model_pool import KEY, PERSONAL_LITELLM_SECRET, SYNC

    from semantica_agent.modules.builds.events import drain
    from semantica_agent.modules.distillation import investigation
    from semantica_agent.modules.distillation.feedback import Feedback, Mention
    from semantica_agent.modules.distillation.models import DistillationProposal
    from semantica_agent.modules.distillation.native_plan import native_concept
    from semantica_agent.modules.distillation.usecases import (
        CreateProposalRequest,
        EvidenceAnchorInput,
    )
    from semantica_agent.modules.documents.models import ZoneADocumentVersion

    client, _, path = setup(chat)
    engine = client.app.state.engine
    peer = _seed_user(chat[1], user_id="r2_peer", username="r2_peer", role_id="user")
    assert client.put(
        "/api/v1/projects/kb_gamma/members",
        json=dict(expected_version=1, members=[dict(user_id="r2_peer", role_id="user")]),
    ).is_success
    assert client.put(KEY, json={"api_key": PERSONAL_LITELLM_SECRET}, headers=peer).is_success
    assert client.post(SYNC, headers=peer).is_success
    other = API + "/" + data(client.post(API, json=KB, headers=peer))["session_id"]

    msg_a = events(client.post(path + "/messages", json=BODY))[0]
    a = data(
        client.post(
            path + "/corrections",
            json=dict(
                message_id=msg_a["message_id"], reason="口径错", expected_definition="排除退票"
            ),
        )
    )
    with Session(engine) as db:
        version = db.scalar(select(ZoneADocumentVersion).filter_by(project_id="kb_gamma"))
        doc_anchor = EvidenceAnchorInput(
            source_type="zone_a",
            doc_id=version.doc_id,
            version_id=version.version_id,
            target_ref="orders.md",
            excerpt="初版",
        )
        job_id = db.get(Feedback, a["item_id"]).job_id
    from hashlib import sha256

    para_v1 = "有效订单排除退票。"
    para_v2 = "有效订单排除退票与作废单。"
    span = dict(doc_id=version.doc_id, version_id=version.version_id, start_line=1, end_line=1)
    draft_req = CreateProposalRequest(
        source="correction",
        title="新订单口径",
        evidence_items=[doc_anchor],
        evidence_refs=[a["item_id"]],
        topic_bindings=[
            dict(
                knowledge_ref="knowledge:air__orders",
                section_anchor="p1",
                content_sha256=sha256(para_v1.encode()).hexdigest(),
                source_evidence_refs=[span],
            )
        ],
        files=[
            dict(
                file_path="knowledge/air/orders.md",
                operation="create",
                yaml_content=f"# 订单口径\n\n{para_v1}\n",
            )
        ],
    )
    monkeypatch.setattr(
        investigation,
        "investigate",
        lambda *args, **kwargs: investigation.InvestigationResult(
            "RESOLVED", proposal=draft_req, evidence=[doc_anchor]
        ),
    )
    execute(client, job_id)
    with Session(engine) as db:
        pid_prop = db.get(Feedback, a["item_id"]).details["proposal_id"]
    proposal_url = ROOT + "/items/" + pid_prop
    saved = data(
        client.patch(
            proposal_url + "/draft",
            json=dict(
                expected_revision=1,
                resolution_ops=[
                    dict(
                        op="verify_correction", conclusion="accepted", source_refs=[a["receipt_id"]]
                    )
                ],
            ),
        )
    )
    approved = data(
        client.post(
            proposal_url + "/decide",
            json=dict(
                action="approve",
                expected_revision=2,
                expected_manifest_sha256=saved["manifest_sha256"],
                expected_evidence_sha256=saved["evidence_sha256"],
                disclosure="confirmed",
            ),
        )
    )
    execute(client, approved["commit_job_id"])
    drain(engine, chat[1])
    published_detail = data(client.get(proposal_url))
    execute(client, published_detail["build_job_id"])

    # Publication must persist adoption before a Web read or a follow-up edit.
    with Session(engine) as db:
        adopted = db.scalar(
            select(Mention.adopted_release_id).filter_by(receipt_id=a["receipt_id"])
        )
        assert adopted
    reopened = data(
        client.patch(
            proposal_url + "/draft",
            json=dict(
                expected_revision=2,
                topic_bindings=[
                    dict(
                        knowledge_ref="knowledge:air__orders",
                        section_anchor="p1",
                        content_sha256=sha256(para_v2.encode()).hexdigest(),
                        source_evidence_refs=[span],
                    )
                ],
                files=[
                    dict(
                        file_path="knowledge/air/orders.md",
                        operation="update",
                        yaml_content=f"# 订单口径\n\n{para_v2}\n",
                    )
                ],
                summary_note="补充检查",
            ),
        )
    )
    assert reopened["current_revision"] == 3
    (mine_after_reopen,) = data(client.get(path + "/corrections"))["items"]
    assert mine_after_reopen["adoption"] == "accepted"
    assert mine_after_reopen["status"] == "adopted_effective"
    assert mine_after_reopen["adopted_release_id"] == adopted
    # Rejecting follow-up draft rev 3 must NOT erase the prior published effective adoption.
    data(
        client.post(
            proposal_url + "/decide",
            json=dict(action="reject", expected_revision=3, comment="维持已发布版本"),
        )
    )
    (mine_after_reject,) = data(client.get(path + "/corrections"))["items"]
    assert mine_after_reject["adoption"] == "accepted"
    assert mine_after_reject["status"] == "adopted_effective"
    assert mine_after_reject["adopted_release_id"] == mine_after_reopen["adopted_release_id"]

    # R2-#1 (B1/B3): Ordinary ask:chat user re-submitting a rejected claim must NOT poison /inbox.
    msg_b = events(
        client.post(
            other + "/messages",
            json=dict(BODY, content="订单口径退票", client_request_id="second"),
            headers=peer,
        )
    )[0]
    b = data(
        client.post(
            other + "/corrections",
            headers=peer,
            json=dict(
                message_id=msg_b["message_id"], reason="重复", expected_definition="包含退票"
            ),
        )
    )
    with Session(engine) as db:
        b_job = db.get(Feedback, b["item_id"]).job_id
    dup_draft = CreateProposalRequest(
        source="correction",
        title="重复口径",
        evidence_items=[doc_anchor],
        evidence_refs=[b["item_id"]],
        files=[
            dict(
                file_path="ontology/dup.ontology.yaml",
                operation="create",
                structured_doc=dict(
                    version="0.3.0.dev0",
                    name="dup",
                    ontology=[native_concept("Dup", "concept:dup__x", "重复项", "包含退票")],
                ),
            )
        ],
    )
    monkeypatch.setattr(
        investigation,
        "investigate",
        lambda *args, **kwargs: investigation.InvestigationResult(
            "RESOLVED", proposal=dup_draft, evidence=[doc_anchor]
        ),
    )
    execute(client, b_job)
    inbox_before = data(client.get(ROOT + "/inbox"))
    assert inbox_before["outstanding_total"] >= 1
    with Session(engine) as db, db.begin():
        b_prop = db.get(Feedback, b["item_id"]).details["proposal_id"]
        assert b_prop is not None
        owner_uid = db.scalar(
            select(DistillationProposal.created_by_user_id).filter_by(proposal_id=pid_prop)
        )
        clustering.authorize(db, "kb_gamma", owner_uid, write=True)
        b_case = db.scalar(select(clustering.Case).filter_by(active_proposal_id=b_prop))
        assert b_case is not None
        b_case.disposition = "previously_rejected"
        b_case.active_proposal_id = None
        db.execute(delete(clustering.Source).where(clustering.Source.proposal_id == b_prop))
    # Project-wide /inbox sync must cleanly handle previously_rejected without 409 poisoning!
    res_inbox = client.get(ROOT + "/inbox")
    assert res_inbox.status_code == 200, res_inbox.text
    with Session(engine) as db:
        assert db.get(DistillationProposal, b_prop).status == "rejected"


def test_r3_opposing_feedback_version_bump_recovers_on_patch(chat, monkeypatch):
    from test_agent_runners_and_probes import _seed_user
    from test_build_incremental import execute
    from test_chat_sessions import API, KB
    from test_personal_model_pool import KEY, PERSONAL_LITELLM_SECRET, SYNC

    from semantica_agent.modules.distillation import investigation
    from semantica_agent.modules.distillation.feedback import Feedback
    from semantica_agent.modules.distillation.native_plan import native_concept
    from semantica_agent.modules.distillation.usecases import (
        CreateProposalRequest,
        EvidenceAnchorInput,
    )
    from semantica_agent.modules.documents.models import ZoneADocumentVersion

    # R3-#1 & #3: Opposing feedback on the SAME Feedback bumps content_version (1 -> 2)
    # and clears proposal_id (preserving prior_proposal_id). Reviewer PATCH must recover
    # the source link via extend_sources() BEFORE verified_inputs(), freeze both signals
    # with verified consent_version/item_id, and allow clean approval.
    client, _, path = setup(chat)
    engine = client.app.state.engine
    peer = _seed_user(chat[1], user_id="r3_peer", username="r3_peer", role_id="user")
    assert client.put(
        "/api/v1/projects/kb_gamma/members",
        json=dict(expected_version=1, members=[dict(user_id="r3_peer", role_id="user")]),
    ).is_success
    assert client.put(KEY, json={"api_key": PERSONAL_LITELLM_SECRET}, headers=peer).is_success
    assert client.post(SYNC, headers=peer).is_success
    other = API + "/" + data(client.post(API, json=KB, headers=peer))["session_id"]

    msg_a = events(client.post(path + "/messages", json=BODY))[0]
    a = data(
        client.post(
            path + "/corrections",
            json=dict(
                message_id=msg_a["message_id"], reason="口径错", expected_definition="排除退票"
            ),
        )
    )
    with Session(engine) as db:
        version = db.scalar(select(ZoneADocumentVersion).filter_by(project_id="kb_gamma"))
        doc_anchor = EvidenceAnchorInput(
            source_type="zone_a",
            doc_id=version.doc_id,
            version_id=version.version_id,
            target_ref="orders.md",
            excerpt="初版",
        )
        job_id = db.get(Feedback, a["item_id"]).job_id
    draft_req = CreateProposalRequest(
        source="correction",
        title="订单口径",
        evidence_items=[doc_anchor],
        evidence_refs=[a["item_id"]],
        files=[
            dict(
                file_path="ontology/air.ontology.yaml",
                operation="create",
                structured_doc=dict(
                    version="0.3.0.dev0",
                    name="air",
                    ontology=[
                        native_concept("Order", "concept:air__order", "有效订单", "排除退票")
                    ],
                ),
            )
        ],
    )
    monkeypatch.setattr(
        investigation,
        "investigate",
        lambda *args, **kwargs: investigation.InvestigationResult(
            "RESOLVED", proposal=draft_req, evidence=[doc_anchor]
        ),
    )
    execute(client, job_id)
    with Session(engine) as db:
        fb = db.get(Feedback, a["item_id"])
        prop_id = fb.details["proposal_id"]
        assert fb.content_version == 1 and prop_id

    # Now peer submits an opposing correction on the same topic -> bumps content_version to 2
    # and clears proposal_id while keeping prior_proposal_id == prop_id.
    msg_b = events(client.post(other + "/messages", json=BODY, headers=peer))[0]
    b = data(
        client.post(
            other + "/corrections",
            headers=peer,
            json=dict(
                message_id=msg_b["message_id"], reason="相反口径", expected_definition="包含退票"
            ),
        )
    )
    assert b["item_id"] == a["item_id"]
    with Session(engine) as db:
        fb = db.get(Feedback, a["item_id"])
        assert fb.content_version == 2
        assert fb.details.get("proposal_id") is None
        assert fb.details.get("prior_proposal_id") == prop_id

    # Reviewer PATCH resolves both mentions -> recovers link, updates source_version to "2".
    proposal_url = ROOT + "/items/" + prop_id
    saved = data(
        client.patch(
            proposal_url + "/draft",
            json=dict(
                expected_revision=1,
                resolution_ops=[
                    dict(
                        op="verify_correction",
                        conclusion="accepted",
                        source_refs=[a["receipt_id"]],
                    ),
                    dict(
                        op="verify_correction",
                        conclusion="rejected",
                        source_refs=[b["receipt_id"]],
                    ),
                ],
            ),
        )
    )
    assert saved["current_revision"] == 2
    assert {s["source_id"] for s in saved["revision_sources"]} >= {
        a["receipt_id"],
        b["receipt_id"],
    }
    assert all(
        s["source_version"] == "2"
        for s in saved["revision_sources"]
        if s["source_channel"] == "correction"
    )
    with Session(engine) as db:
        assert db.get(Feedback, a["item_id"]).details["proposal_id"] == prop_id
    approved = data(
        client.post(
            proposal_url + "/decide",
            json=dict(
                action="approve",
                expected_revision=2,
                expected_manifest_sha256=saved["manifest_sha256"],
                expected_evidence_sha256=saved["evidence_sha256"],
                disclosure="confirmed",
            ),
        )
    )
    assert approved["status"] == "approved"


def test_r4_native_plan_multi_target_same_new_draft_ontology_preserves_both():
    from semantica_agent.modules.distillation.evidence_identity import Rule
    from semantica_agent.modules.distillation.native_plan import (
        Claim,
        NativePlan,
        _domain,
        native_concept,
    )

    # R4 Blocking #1: When an uncommitted new ontology file exists in draft_docs
    # (base is None) and two distinct targets synthesize into that same domain in one batch,
    # both targets' concepts and rules PLUS the draft's original concept must be preserved.
    domain = "航旅新域"
    stem = _domain(domain)
    path = f"ontology/{stem}.ontology.yaml"
    seed = native_concept("SeedItem", f"concept:{stem}__seed", "已有草稿项", "草稿自带说明。")
    draft_doc = dict(version="0.3.0.dev0", name=stem, description=domain, ontology=[seed])
    base_rule = dict(
        business_domain=domain,
        applicable_scope="全渠道",
        statement_type="definition",
        effective_from=None,
        effective_to=None,
        formula=None,
        unit="单",
        precision="整数",
        grain="订单",
        conditions=[],
        exceptions=[],
    )
    claims = [
        Claim(
            statement=Rule(
                target="有效订单",
                object="订单",
                assertion="有效订单需已出票。",
                **base_rule,
            ),
        ),
        Claim(
            statement=Rule(
                target="有效航段",
                object="航段",
                assertion="有效航段需已起飞。",
                **base_rule,
            ),
        ),
    ]
    plan = NativePlan({}, claims, warehouse=False)
    plan.include_draft(path, draft_doc)
    changes = plan.build()
    assert path in plan.augmented
    ont_changes = [c for c in changes if c.file_path == path]
    assert len(ont_changes) == 1
    doc = ont_changes[0].structured_doc
    names = [c["annotations"]["semantica"]["display_name"] for c in doc["ontology"]]
    assert {"已有草稿项", "有效订单", "有效航段"}.issubset(set(names))
    rules = doc.get("annotations", {}).get("semantica", {}).get("rules", [])
    assert len(rules) == 2
    assert {r["description"] for r in rules} == {"有效订单需已出票。", "有效航段需已起飞。"}
