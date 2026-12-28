"""BC1 regression tests: O(1) bounded queries, lock-free reads, server-side filters & pagination."""

from __future__ import annotations

import base64
import json
import zlib
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.orm import Session
from test_chat_runs import BODY, events, setup
from test_chat_sessions import chat as chat
from test_chat_sessions import data
from test_feedback import ROOT

from semantica_agent.modules.distillation.evolution_models import (
    EvolutionCase,
    EvolutionCaseSignal,
    EvolutionSignal,
)
from semantica_agent.modules.distillation.models import (
    DistillationProposal,
    DistillationRevision,
)
from semantica_agent.modules.projects.models import Project

_BASE_TIME = datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)


def _seed_case_and_proposal(
    db: Session,
    *,
    pid: str,
    owner: str,
    idx: int,
    state: str = "NEEDS_REVIEW",
    priority: str = "P2",
    source: str = "gaps",
    target_ref: str | None = None,
    owner_user_id: str | None = None,
    proposal_status: str | None = "pending_review",
    proposal_title: str | None = None,
    layer_dir: str = "ontology",
    signal_summaries: list[str] | None = None,
    updated_offset_hours: int = 0,
    conflict_flag: bool = False,
) -> tuple[str, str | None]:
    ts = _BASE_TIME + timedelta(hours=updated_offset_hours, minutes=idx)
    case_id = f"case_bc1_{idx:03d}"
    prop_id = f"prop_bc1_{idx:03d}" if proposal_status is not None else None
    if prop_id is not None:
        db.add(
            DistillationProposal(
                proposal_id=prop_id,
                project_id=pid,
                source=source,
                status=proposal_status,
                current_revision=1,
                title=f"提案标题_{idx:03d}" if proposal_title is None else proposal_title,
                summary="",
                evidence_fingerprint=f"fp_bc1_{idx:03d}",
                evidence_refs_json=json.dumps([f"ref:{idx}"] * 20),
                field_pairs_json=json.dumps([{"old": "a", "new": "b"}] * 20),
                created_by_user_id=owner,
                created_by_username="admin",
                created_at=ts,
                updated_at=ts,
            )
        )
        db.flush()
        if layer_dir == "scenarios":
            files_json = json.dumps(
                [{"file_path": "scenarios/air.scenario.yaml", "operation": "update"}]
            )
            impact_json = json.dumps({"ref": "scenario:air__adp"})
        else:
            prefix = "semantic_models" if layer_dir == "semantic" else layer_dir
            ext = "md" if layer_dir == "knowledge" else "yaml"
            files_json = json.dumps(
                [{"file_path": f"{prefix}/item_{idx:03d}.{ext}", "operation": "update"}]
            )
            impact_json = "{}"
        db.add(
            DistillationRevision(
                revision_id=f"rev_bc1_{idx:03d}",
                proposal_id=prop_id,
                project_id=pid,
                revision=1,
                manifest_sha256=f"{idx:064x}",
                files_json=files_json,
                impact_summary_json=impact_json,
                edited_by_user_id=owner,
                edited_by_username="admin",
                created_at=ts,
            )
        )
    db.add(
        EvolutionCase(
            case_id=case_id,
            project_id=pid,
            subject_key=f"subj_bc1_{idx:03d}",
            target_ref=target_ref,
            target_kind=target_ref.partition(":")[0] if target_ref else None,
            state=state,
            priority=priority,
            generation=1,
            owner_user_id=owner_user_id,
            active_proposal_id=prop_id,
            signal_count=len(signal_summaries or ["默认线索"]),
            distinct_user_count=1,
            conflict_flag=conflict_flag,
            created_at=ts,
            updated_at=ts,
        )
    )
    db.flush()
    for s_idx, text in enumerate(
        signal_summaries
        if signal_summaries is not None
        else ([] if source == "manual" else [f"线索摘要_{idx:03d}"])
    ):
        sig_id = f"sig_bc1_{idx:03d}_{s_idx}"
        db.add(
            EvolutionSignal(
                signal_id=sig_id,
                project_id=pid,
                source_key=f"src_bc1_{idx:03d}_{s_idx}",
                channel=source if source in ("correction", "gaps", "coldstart") else "gaps",
                actor_user_id=owner,
                evidence_role="USAGE_HINT",
                redacted_summary=text,
                target_ref=target_ref,
                subject_key=f"subj_bc1_{idx:03d}",
                created_at=ts + timedelta(seconds=s_idx),
            )
        )
        db.flush()
        db.add(
            EvolutionCaseSignal(
                project_id=pid,
                case_id=case_id,
                signal_id=sig_id,
                linked_at=ts + timedelta(seconds=s_idx),
            )
        )
    return case_id, prop_id


def _capture_sql(engine, fn):
    selects: list[str] = []
    writes_or_locks: list[str] = []

    def listener(conn, cursor, statement, parameters, context, executemany):
        upper = statement.lstrip().upper()
        if upper.startswith("SELECT"):
            if "FOR UPDATE" in upper:
                writes_or_locks.append(statement)
            else:
                selects.append(statement)
        elif upper.startswith(("INSERT", "UPDATE", "DELETE", "BEGIN IMMEDIATE")):
            writes_or_locks.append(statement)

    event.listen(engine, "before_cursor_execute", listener)
    try:
        result = fn()
    finally:
        event.remove(engine, "before_cursor_execute", listener)
    return result, selects, writes_or_locks


def test_inbox_query_count_is_o1_independent_of_row_count_and_lock_free(chat, monkeypatch):
    from semantica_agent.modules.distillation.evolution import clustering

    client, _, path = setup(chat)
    engine = client.app.state.engine
    pid = "kb_gamma"

    # Seed one real processed feedback so _has_pending_sync exercises the Feedback path.
    mid = events(client.post(path + "/messages", json=BODY))[0]["message_id"]
    data(
        client.post(
            path + "/corrections",
            json=dict(message_id=mid, reason="核对", expected_definition="排除退票"),
        )
    )
    # Initial GET /inbox completes any pending sync.
    assert client.get(ROOT + "/inbox").status_code == 200

    with Session(engine) as db, db.begin():
        owner = db.get(Project, pid).created_by
        for idx in range(4):
            _seed_case_and_proposal(
                db,
                pid=pid,
                owner=owner,
                idx=idx,
                layer_dir="ontology" if idx % 2 == 0 else "mappings",
                proposal_title=f"指标定义_{idx:03d}" if idx % 2 == 0 else "",
                signal_summaries=[f"信号文本_{idx:03d}", f"次要信号_{idx:03d}"],
            )

    small_page1, small_s1, small_w1 = _capture_sql(
        engine, lambda: data(client.get(ROOT + "/inbox", params=dict(page_size=2)))
    )
    assert not small_w1, f"Unexpected write/lock on steady-state inbox GET: {small_w1}"
    small_page2, small_s2, small_w2 = _capture_sql(
        engine,
        lambda: data(
            client.get(
                ROOT + "/inbox",
                params=dict(page=2, page_size=2, snapshot_id=small_page1["snapshot_id"]),
            )
        ),
    )
    assert not small_w2
    assert len(small_page2["items"]) == 2

    small_filtered, small_sf, small_wf = _capture_sql(
        engine,
        lambda: data(
            client.get(
                ROOT + "/inbox",
                params=dict(
                    search="指标定义", layer="ontology", status="NEEDS_REVIEW", page_size=2
                ),
            )
        ),
    )
    assert not small_wf
    assert small_filtered["total"] == 2

    # Scale row count by 15x (60 more cases + 60 proposals + 180 signals).
    with Session(engine) as db, db.begin():
        owner = db.get(Project, pid).created_by
        for idx in range(4, 64):
            _seed_case_and_proposal(
                db,
                pid=pid,
                owner=owner,
                idx=idx,
                layer_dir="ontology" if idx % 2 == 0 else "mappings",
                proposal_title=f"指标定义_{idx:03d}" if idx % 2 == 0 else "",
                signal_summaries=[f"信号文本_{idx:03d}", f"次要信号_{idx:03d}", f"补充_{idx:03d}"],
            )

    auth_calls = 0
    real_authorize = clustering.authorize

    def tracked_authorize(*args, **kwargs):
        nonlocal auth_calls
        auth_calls += 1
        return real_authorize(*args, **kwargs)

    monkeypatch.setattr(clustering, "authorize", tracked_authorize)
    large_page1, large_s1, large_w1 = _capture_sql(
        engine, lambda: data(client.get(ROOT + "/inbox", params=dict(page_size=2)))
    )
    assert not large_w1
    assert large_page1["total"] == 65
    # Strictly O(1) bounded queries & single read_snapshot/authorize cycle on steady state.
    assert auth_calls == 1
    assert len(large_s1) <= len(small_s1)
    assert len(large_s1) <= 13
    assert not any("evidence_refs_json" in sql or "field_pairs_json" in sql for sql in large_s1)

    large_page2, large_s2, large_w2 = _capture_sql(
        engine,
        lambda: data(
            client.get(
                ROOT + "/inbox",
                params=dict(page=2, page_size=2, snapshot_id=large_page1["snapshot_id"]),
            )
        ),
    )
    assert not large_w2
    assert len(large_page2["items"]) == 2
    assert len(large_s2) <= len(small_s2)
    assert len(large_s2) <= 8

    large_filtered, large_sf, large_wf = _capture_sql(
        engine,
        lambda: data(
            client.get(
                ROOT + "/inbox",
                params=dict(
                    search="指标定义", layer="ontology", status="NEEDS_REVIEW", page_size=2
                ),
            )
        ),
    )
    assert not large_wf
    assert large_filtered["total"] == 32
    assert len(large_sf) <= len(small_sf)
    assert len(large_sf) <= 16


def test_inbox_server_side_filters_and_snapshot_pagination_accuracy(chat):
    client, _, _ = setup(chat)
    engine = client.app.state.engine
    pid = "kb_gamma"

    with Session(engine) as db, db.begin():
        owner = db.get(Project, pid).created_by
        # 0: P0 conflicted ontology, actionable, pending_metric
        _seed_case_and_proposal(
            db,
            pid=pid,
            owner=owner,
            idx=0,
            state="CONFLICTED",
            priority="P0",
            source="correction",
            target_ref="pending_metric:air__gmv",
            proposal_status="pending_review",
            proposal_title="机票 GMV 口径待转正",
            layer_dir="ontology",
            updated_offset_hours=10,
            conflict_flag=True,
        )
        # 1: P1 mappings, actionable, title from signal summary
        _seed_case_and_proposal(
            db,
            pid=pid,
            owner=owner,
            idx=1,
            state="OPEN",
            priority="P1",
            source="gaps",
            target_ref="binding:air__sales",
            proposal_status=None,
            signal_summaries=["航段映射缺失待核对"],
            updated_offset_hours=9,
        )
        # 2: P1 semantic, waiting_others (assigned to peer)
        _seed_case_and_proposal(
            db,
            pid=pid,
            owner=owner,
            idx=2,
            state="NEEDS_REVIEW",
            priority="P1",
            source="manual",
            owner_user_id="other_reviewer",
            target_ref="metric:air__net_sales",
            proposal_status="pending_review",
            proposal_title="净销售额指标",
            layer_dir="semantic",
            updated_offset_hours=8,
        )
        # 3: P2 scenarios, waiting_system (INVESTIGATING)
        _seed_case_and_proposal(
            db,
            pid=pid,
            owner=owner,
            idx=3,
            state="INVESTIGATING",
            priority="P2",
            source="coldstart",
            target_ref="scenario:air__adp",
            proposal_status="pending_review",
            proposal_title="ADP 场景分析",
            layer_dir="scenarios",
            updated_offset_hours=7,
        )
        # 4: P2 knowledge, VERIFIED_RESOLVED (excluded from outstanding_total)
        _seed_case_and_proposal(
            db,
            pid=pid,
            owner=owner,
            idx=4,
            state="VERIFIED_RESOLVED",
            priority="P2",
            source="gaps",
            target_ref="knowledge:air__faq",
            proposal_status=None,
            signal_summaries=["退改签说明已解决"],
            updated_offset_hours=6,
        )
        # 5: P3 ontology, actionable, older timestamp
        _seed_case_and_proposal(
            db,
            pid=pid,
            owner=owner,
            idx=5,
            state="NEEDS_REVIEW",
            priority="P3",
            source="correction",
            target_ref="concept:air__refund",
            proposal_status="pending_review",
            proposal_title="退票概念定义",
            layer_dir="ontology",
            updated_offset_hours=-48,
        )

    all_page = data(client.get(ROOT + "/inbox", params=dict(page_size=10)))
    assert all_page["total"] == 6
    assert all_page["outstanding_total"] == 5
    assert all_page["by_source"] == {"correction": 2, "gaps": 1, "manual": 1, "coldstart": 1}

    # Filter by view=actionable + page_size=2 -> 3 items across 2 pages
    p1 = data(client.get(ROOT + "/inbox", params=dict(view="actionable", page_size=2)))
    assert p1["total"] == 3
    assert p1["total_pages"] == 2
    assert p1["outstanding_total"] == 5
    assert [r["case_id"] for r in p1["items"]] == [
        "case_bc1_000",
        "case_bc1_001",
    ]
    p2 = data(
        client.get(
            ROOT + "/inbox",
            params=dict(view="actionable", page=2, page_size=2, snapshot_id=p1["snapshot_id"]),
        )
    )
    assert [r["case_id"] for r in p2["items"]] == ["case_bc1_005"]

    # Changing filter while reusing snapshot_id must return 409
    mismatch = client.get(
        ROOT + "/inbox",
        params=dict(
            view="actionable",
            priority="P0",
            page=2,
            page_size=2,
            snapshot_id=p1["snapshot_id"],
        ),
    )
    assert mismatch.status_code == 409
    assert mismatch.json()["code"] == "INBOX_SNAPSHOT_EXPIRED"

    # page > 1 without snapshot_id must return 409
    assert client.get(ROOT + "/inbox", params=dict(page=2)).status_code == 409

    # Individual & combined server-side filters
    assert [
        r["case_id"] for r in data(client.get(ROOT + "/inbox", params=dict(status="OPEN")))["items"]
    ] == ["case_bc1_001"]
    assert [
        r["case_id"]
        for r in data(client.get(ROOT + "/inbox", params=dict(layer="mappings")))["items"]
    ] == ["case_bc1_001"]
    assert [
        r["case_id"]
        for r in data(client.get(ROOT + "/inbox", params=dict(layer="semantic")))["items"]
    ] == ["case_bc1_002"]
    assert [
        r["case_id"]
        for r in data(client.get(ROOT + "/inbox", params=dict(layer="scenarios")))["items"]
    ] == ["case_bc1_003"]
    assert [
        r["case_id"]
        for r in data(client.get(ROOT + "/inbox", params=dict(layer="knowledge")))["items"]
    ] == ["case_bc1_004"]
    assert [
        r["case_id"]
        for r in data(
            client.get(ROOT + "/inbox", params=dict(layer="ontology", source="correction"))
        )["items"]
    ] == ["case_bc1_000", "case_bc1_005"]

    # Search by title / signal summary / target_ref / case_id; snapshot_id hides search text.
    searched = data(client.get(ROOT + "/inbox", params=dict(search="航段映射")))
    assert [r["case_id"] for r in searched["items"]] == ["case_bc1_001"]
    tok = searched["snapshot_id"]
    raw = base64.b64decode(tok + "=" * (-len(tok) % 4), altchars=b"-_", validate=True)
    decoded = zlib.decompress(raw[32:]).decode()
    assert "航段映射" not in decoded

    assert [
        r["case_id"]
        for r in data(client.get(ROOT + "/inbox", params=dict(pending_metric=True)))["items"]
    ] == ["case_bc1_000"]
    assert [
        r["case_id"]
        for r in data(client.get(ROOT + "/inbox", params=dict(next_action="wait_owner")))["items"]
    ] == ["case_bc1_002"]
    assert [
        r["case_id"]
        for r in data(client.get(ROOT + "/inbox", params=dict(requires_action=False)))["items"]
    ] == ["case_bc1_002", "case_bc1_003", "case_bc1_004"]

    cutoff_ms = int((_BASE_TIME + timedelta(hours=1)).timestamp() * 1000)
    recent = data(client.get(ROOT + "/inbox", params=dict(updated_since=cutoff_ms)))
    assert "case_bc1_005" not in {r["case_id"] for r in recent["items"]}
    assert recent["total"] == 5

    # N1 & N4: ISO 8601 updated_since, whitespace/case normalization, and keyword fallback.
    iso_recent = data(
        client.get(
            ROOT + "/inbox",
            params=dict(updated_since=(_BASE_TIME + timedelta(hours=1)).isoformat()),
        )
    )
    assert iso_recent["total"] == 5
    normalized_hits = data(
        client.get(
            ROOT + "/inbox",
            params=dict(status="  needs_review  ", layer="  ONTOLOGY  ", priority=" p3 "),
        )
    )
    assert [r["case_id"] for r in normalized_hits["items"]] == ["case_bc1_005"]
    fallback_search = data(
        client.get(ROOT + "/inbox", params=dict(keyword="   ", search="航段映射"))
    )
    assert [r["case_id"] for r in fallback_search["items"]] == ["case_bc1_001"]

    # N1: extreme or invalid filter inputs must return 422, never 500 or silent 200.
    for bad_params in [
        dict(updated_since="999999999999999999999"),
        dict(updated_since="-1"),
        dict(updated_since="NaN"),
        dict(updated_since="not-a-timestamp"),
        dict(status="UNKNOWN_STATE"),
        dict(layer="unknown_layer"),
        dict(priority="P9"),
        dict(next_action="invalid_action"),
    ]:
        bad = client.get(ROOT + "/inbox", params=bad_params)
        assert bad.status_code == 422, (bad_params, bad.status_code, bad.text)


def test_inbox_target_ref_layer_mapping_all_prefixes(chat):
    client, _, _ = setup(chat)
    engine = client.app.state.engine
    pid = "kb_gamma"
    prefix_cases = [
        ("concept:air__order", "ontology"),
        ("rule:air__no_refund", "ontology"),
        ("pending_metric:air__gmv", "ontology"),
        ("scenario:air__adp", "scenarios"),
        ("dataset:air.sales", "semantic"),
        ("field:air.sales.net_amt", "semantic"),
        ("metric:air__net_sales", "semantic"),
        ("join:air__sales_orders", "semantic"),
        ("mapping:air.sales", "mappings"),
        ("segment:air__vip", "mappings"),
        ("binding:air__order", "mappings"),
        ("knowledge:air__faq", "knowledge"),
    ]
    with Session(engine) as db, db.begin():
        owner = db.get(Project, pid).created_by
        for idx, (ref, _expected_layer) in enumerate(prefix_cases):
            _seed_case_and_proposal(
                db,
                pid=pid,
                owner=owner,
                idx=idx,
                state="OPEN",
                source="gaps",
                target_ref=ref,
                proposal_status=None,
                signal_summaries=[f"无提案_{idx}"],
            )

    for layer_name in ("ontology", "semantic", "mappings", "scenarios", "knowledge"):
        expected = {
            f"case_bc1_{idx:03d}"
            for idx, (_ref, expected_layer) in enumerate(prefix_cases)
            if expected_layer == layer_name
        }
        actual = {
            r["case_id"]
            for r in data(client.get(ROOT + "/inbox", params=dict(layer=layer_name, page_size=50)))[
                "items"
            ]
        }
        assert actual == expected, (layer_name, actual, expected)


def test_inbox_read_snapshot_prevents_concurrent_r1_r2_tearing(chat, monkeypatch):
    from semantica_agent.modules.distillation.evolution import inbox as inbox_mod

    client, _, _ = setup(chat)
    engine = client.app.state.engine
    pid = "kb_gamma"
    with engine.connect() as conn:
        conn.exec_driver_sql("PRAGMA journal_mode=WAL")

    with Session(engine) as db, db.begin():
        owner = db.get(Project, pid).created_by
        _seed_case_and_proposal(
            db,
            pid=pid,
            owner=owner,
            idx=1,
            state="NEEDS_REVIEW",
            source="manual",
            proposal_status="pending_review",
            proposal_title="R1本体标题",
            layer_dir="ontology",
        )

    real_layer_pids = inbox_mod._layer_proposal_ids
    raced = {"done": False}

    def commit_r2_mid_snapshot(db, pid_arg, proposal_ids, layer):
        if not raced["done"]:
            raced["done"] = True
            with Session(engine) as wdb, wdb.begin():
                prop = wdb.get(DistillationProposal, "prop_bc1_001")
                prop.current_revision = 2
                prop.title = "R2映射标题"
                wdb.add(
                    DistillationRevision(
                        revision_id="rev_bc1_001_r2",
                        proposal_id="prop_bc1_001",
                        project_id=pid,
                        revision=2,
                        manifest_sha256="b" * 64,
                        files_json=json.dumps(
                            [{"file_path": "mappings/r2.mapping.yaml", "operation": "update"}]
                        ),
                        impact_summary_json="{}",
                        edited_by_user_id=prop.created_by_user_id,
                        edited_by_username="admin",
                        created_at=_BASE_TIME + timedelta(hours=1),
                    )
                )
        return real_layer_pids(db, pid_arg, proposal_ids, layer)

    monkeypatch.setattr(inbox_mod, "_layer_proposal_ids", commit_r2_mid_snapshot)

    # Request A enters read_snapshot during R1; mid-flight R2 commits on another connection.
    # Because _snapshot, _layer_proposal_ids, and _page share one read_snapshot, Request A must
    # return consistent R1 (ontology + "R1本体标题"), never mixed R2 title + R1 layer.
    snap_res = data(client.get(ROOT + "/inbox", params=dict(layer="ontology")))
    assert raced["done"]
    assert snap_res["total"] == 1
    assert snap_res["items"][0]["title"] == "R1本体标题"

    # Subsequent reads see consistent R2 (no longer in ontology, now in mappings with R2 title).
    assert data(client.get(ROOT + "/inbox", params=dict(layer="ontology")))["total"] == 0
    r2_mappings = data(client.get(ROOT + "/inbox", params=dict(layer="mappings")))
    assert [r["title"] for r in r2_mappings["items"]] == ["R2映射标题"]


def test_inbox_concurrent_reads_succeed_without_write_lock_contention(chat):
    client, _, path = setup(chat)
    engine = client.app.state.engine
    pid = "kb_gamma"
    mid = events(client.post(path + "/messages", json=BODY))[0]["message_id"]
    data(
        client.post(
            path + "/corrections",
            json=dict(message_id=mid, reason="并发", expected_definition="排除退票"),
        )
    )
    assert client.get(ROOT + "/inbox").status_code == 200

    with Session(engine) as db, db.begin():
        owner = db.get(Project, pid).created_by
        for idx in range(15):
            _seed_case_and_proposal(
                db,
                pid=pid,
                owner=owner,
                idx=idx,
                layer_dir="ontology" if idx % 2 == 0 else "semantic",
            )

    headers = dict(client.headers)
    cookies = dict(client.cookies)

    def worker(i: int):
        with TestClient(client.app, headers=headers, cookies=cookies) as local_client:
            res = local_client.get(
                ROOT + "/inbox",
                params=dict(
                    layer="ontology" if i % 2 == 0 else None,
                    page_size=5,
                ),
            )
            assert res.status_code == 200, res.text
            return res.json()["data"]

    def run_concurrent():
        with ThreadPoolExecutor(max_workers=4) as pool:
            return list(pool.map(worker, range(8)))

    results, _, writes_or_locks = _capture_sql(engine, run_concurrent)
    assert len(results) == 8
    assert all(r["outstanding_total"] == 16 for r in results)
    assert not writes_or_locks
