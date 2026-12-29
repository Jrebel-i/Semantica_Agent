"""Compatibility reads must preserve the published seal and enforce live consent."""

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import event, select
from sqlalchemy.orm import Session
from test_zone_c_git_commit import manual_revision as manual_revision

from semantica_agent.core.errors import AppError
from semantica_agent.modules.builds import indexes, views, visibility
from semantica_agent.modules.builds.graph_utils import manifest_dependencies, walk_graph
from semantica_agent.modules.builds.models import Build, CurrentRelease
from semantica_agent.modules.builds.policy import digest
from semantica_agent.modules.builds.release_projection import project_release
from semantica_agent.modules.distillation.evolution_models import (
    CliEvolutionClue,
    EvolutionRevisionSource,
)
from semantica_agent.modules.distillation.models import DistillationProposal, DistillationRevision
from semantica_agent.modules.documents import snapshots
from semantica_agent.modules.documents.models import ZoneASnapshotEvent
from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.semantics.native import REVISION

PID = "proj_air"


def legacy():
    return dict(
        project_id=PID, build_contract_version="s17.5", ossie_revision=REVISION,
        a_version="a1", b_version=None, c_commit="commit", documents={}, mentions=[],
        reviews={}, evidence_manifest=[], topics={}, metric_index={}, coverage_index={},
        a_policy={"online_recall": True}, policy={}, index_config=indexes.fixture_config(),
        chunks=[], pending_disables={"old": "lock"}, recovery_proofs={}, join_failures={},
        quarantine={
            "dataset:d": ["grain_proof"], "field:f": ["b1_missing_column"],
            "metric:m": ["evidence_damaged", "join_proof"], "metric:old": ["已废弃：旧口径"],
            "table:t": ["grain_proof"], "table:other": ["lineage_only"],
            "table:private": ["blocked"],
        },
        graph=[
            dict(id="table:t", zone="B", kind="table", payload={"query_policy": "queryable"},
                 sources=[], reverse_refs=[]),
            dict(id="metric:m", zone="C", kind="metric", sources=["field:f"],
                 payload={"expression": {"sql": "sum(f)"}}, sql_eligible=False, reverse_refs=[]),
            dict(id="pending_metric:p", zone="C", kind="pending_metric", sources=[],
                 payload={}, reverse_refs=[], sql_eligible=False),
        ],
        evidence={
            ref: dict(status="invalid", sql_eligible=False, file_path="model.yaml",
                      sources=sources, payload={"display_name": "销售额"})
            for ref, sources in {
                "dataset:d": ["table:t"], "field:f": ["dataset:d", "absent"],
                "metric:m": ["field:f"], "metric:old": [],
            }.items()
        },
    )


@pytest.fixture
def release_db(manual_revision):
    client, settings, draft = manual_revision
    engine = client.app.state.engine
    with Session(engine) as db:
        uid = db.get(DistillationProposal, draft["proposal_id"]).created_by_user_id
    statements = []

    def record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement.lower())

    event.listen(engine, "before_cursor_execute", record)
    try:
        yield engine, settings, uid, draft["proposal_id"]
        assert statements and not any("knowledge_disables" in sql for sql in statements)
    finally:
        event.remove(engine, "before_cursor_execute", record)


def publish(engine, uid, view, *, current=True):
    version = uuid4().hex
    raw = json.dumps(view, indent=2, ensure_ascii=False)
    now = datetime.now(UTC)
    with Session(engine) as db, db.begin():
        db.add(BackgroundJob(job_id=version, project_id=PID, user_id=uid, kind="build",
                             dedupe_key=version, state="succeeded", input_version="1",
                             payload_json="{}", created_at=now, updated_at=now))
        db.flush()
        db.add(Build(job_id=version, project_id=PID, release_id=version, trigger_reason="test",
                     c_commit=view["c_commit"], manifest=raw, published_digest=digest(raw),
                     stage="published", graph_count=len(view["graph"]),
                     graph_total=len(view["graph"]), chunk_count=len(view["chunks"]),
                     chunk_total=len(view["chunks"])))
        db.flush()
        if current:
            db.add(CurrentRelease(project_id=PID, release_id=version))
    store = indexes.Indexes(indexes.LocalStores(engine, PID), view["index_config"])
    store.write_graph(version, view["graph"])
    store.write_vectors(version, view["chunks"])
    return version, raw


@pytest.mark.parametrize("contract", ["s17.5", "s18.0"])
def test_raw_seal_and_read_only_projection(release_db, contract):
    engine, settings, uid, _ = release_db
    view = legacy()
    view["build_contract_version"] = contract
    version, raw = publish(engine, uid, view)
    release = views.read_release(engine, settings, PID, user_id=uid)
    assert release.manifest_digest == digest(raw)
    assert release.member_count == 3
    assert release.manifest["evidence"]["field:f"]["sql_eligible"] is True
    with Session(engine) as db, db.begin():
        project = db.get(Project, PID)
        assert views.runtime_impacts(db, settings, project, view) == {}
        assert views._runtime_blocks(db, settings, project, view) == {}
        assert views._runtime_blocks(db, settings, project, view, include_quarantine=True) == {
            "metric:old": ["已废弃：旧口径"], "table:other": ["lineage_only"],
            "table:private": ["blocked"],
        }
        build = db.get(Build, version)
        assert build.manifest == raw
        build.manifest = raw + " "
    with pytest.raises(AppError) as exc:
        views.read_release(engine, settings, PID, user_id=uid)
    assert exc.value.code == "RELEASE_INVALID"
    with Session(engine) as db, db.begin():
        build = db.get(Build, version)
        build.manifest = json.dumps(release.manifest)
        build.published_digest = digest(build.manifest)
    with pytest.raises(AppError) as exc:
        views.read_release(engine, settings, PID, user_id=uid)
    assert exc.value.code == "RELEASE_UNAVAILABLE"


def test_projection_restores_missing_sources_and_preserves_caller():
    raw = legacy()
    raw["release_id"] = "pinned"
    raw["graph"].append(
        dict(
            id="scenario:s", zone="C", kind="scenario", sources=[], reverse_refs=[],
            payload={"metric_groups": [{"metrics": ["metric:m"]}]},
        )
    )
    raw["graph"].append(
        dict(
            id="metric:pending_real", zone="C", kind="pending_metric", sources=[], reverse_refs=[],
            payload={"depends_on_metrics": ["metric:m"]}, sql_eligible=False,
        )
    )
    raw["graph"] = [n for n in raw["graph"] if n["id"] != "metric:m"]
    raw["evidence"]["pending_metric:p"] = {"sql_eligible": False}
    raw["graph"].append(dict(id="table:hidden", zone="B", payload={"query_policy": "blocked"}))
    raw["quarantine"]["table:hidden"] = ["grain_proof"]
    before = json.dumps(raw)
    view = project_release(raw)
    assert view["quarantine"] == {
        "metric:old": ["已废弃：旧口径"], "table:other": ["lineage_only"],
        "table:private": ["blocked"], "table:hidden": ["blocked"],
    }
    obsolete = {"pending_disables", "recovery_proofs", "join_failures"}
    assert not obsolete.intersection(view)
    for key in raw.keys() - obsolete - {"quarantine", "graph", "evidence"}:
        assert view[key] == raw[key]
    nodes = {node["id"]: node for node in view["graph"]}
    assert "metric:old" not in nodes and "absent" not in nodes
    assert nodes["table:t"]["reverse_refs"] == ["dataset:d"]
    assert nodes["dataset:d"]["reverse_refs"] == ["field:f"]
    assert nodes["metric:m"]["reverse_refs"] == ["metric:pending_real", "scenario:s"]
    assert nodes["scenario:s"]["sources"] == ["metric:m"]
    assert nodes["metric:pending_real"]["sources"] == ["metric:m"]
    assert nodes["metric:pending_real"]["sql_eligible"] is False
    assert nodes["field:f"] == dict(
        id="field:f", zone="C", kind="field", name="销售额", file_path="model.yaml",
        sources=["dataset:d", "absent"], reverse_refs=["metric:m"], sql_eligible=True,
        payload={"display_name": "销售额"},
    )
    for ref in ("dataset:d", "field:f", "metric:m"):
        assert nodes[ref]["sql_eligible"] is True
        assert view["evidence"][ref]["status"] == "valid"
        assert view["evidence"][ref]["sql_eligible"] is True
    assert nodes["pending_metric:p"]["sql_eligible"] is False
    assert view["evidence"]["pending_metric:p"]["sql_eligible"] is False
    assert project_release(view) == view
    view["reviews"]["model.yaml"] = {}
    nodes["table:t"]["payload"].clear()
    assert json.dumps(raw) == before


def test_graph_cycles_missing_metrics_and_duplicate_sources():
    view = legacy()
    view["evidence"].update({
        "metric:a": {"payload": {"depends_on_metrics": ["metric:b"]}},
        "metric:b": {"payload": {"expression_dependencies": ["metric:a"]}},
        "metric:c": {"sources": ["metric:b"]},
        "metric:d": {"payload": {"deprecated": {"replacement_ref": "metric:gone"}}},
    })
    view["graph"].append({"id": "scenario:s", "sources": ["metric:c"]})
    edges, unresolved = manifest_dependencies(view)
    assert unresolved == {"metric:a", "metric:b", "metric:c", "metric:d"}
    assert walk_graph(edges, iter(["metric:a", "metric:a"])) == {
        "metric:a", "metric:b", "metric:c", "scenario:s",
    }
    assert walk_graph(edges, ["table:t"]) == {"table:t", "dataset:d", "field:f", "metric:m"}


def test_source_failures_retry_damaged_snapshot_and_keep_withdrawals(release_db, monkeypatch):
    engine, _, _, _ = release_db
    view = legacy()
    view["documents"] = {"doc": {"event_id": 0, "snapshot_sha256": "0" * 64}}
    with Session(engine) as db:
        rev = db.scalar(
            select(DistillationRevision)
            .join(
                DistillationProposal,
                DistillationProposal.proposal_id == DistillationRevision.proposal_id,
            )
            .where(DistillationProposal.status == "approved")
        )
        view["evidence_manifest"] = [dict(
            entity_ref="knowledge:a", anchors=[["doc", "v"]], section_anchor="section",
            proposal_id=rev.proposal_id, revision=rev.revision, evidence_sha256=rev.evidence_sha256,
            source_evidence_sha256="anchor",
        )]
        assert visibility.source_failures(db, view, online_recall=True) == {
            "knowledge:a": {("evidence_damaged", "anchor")}
        }
        monkeypatch.setattr(snapshots, "verified_payload", lambda *args: {})
        assert visibility.source_failures(db, view, online_recall=True) == {}
        withdrawal = ZoneASnapshotEvent(
            project_id=PID, doc_id="doc", version_id="v", kind="withdrawn",
            snapshot_sha256="0" * 64, created_at=datetime.now(UTC),
        )
        db.add(withdrawal)
        db.flush()
        for recall in (False, True):
            assert visibility.source_failures(db, view, online_recall=recall) == {
                "knowledge:a": {("source_withdrawn", str(withdrawal.event_id))}
            }
        assert not (db.new or db.dirty or db.deleted)


def test_withdrawal_and_revoked_consent_filter_pinned_reads_and_commit(release_db, monkeypatch):
    engine, settings, uid, proposal_id = release_db
    now = datetime.now(UTC)
    view = legacy()
    view["documents"] = {"doc": {"event_id": 0, "version_id": "v", "snapshot_sha256": "0" * 64}}
    view["mentions"] = [{"doc_id": "doc"}]
    view["graph"].extend([
        dict(id="doc", zone="A", kind="document", sources=[], reverse_refs=["section"]),
        dict(
            id="section", zone="A", kind="section", doc_id="doc",
            sources=["doc"], reverse_refs=[],
        ),
    ])
    view["chunks"] = [dict(id="section:0", source="section", zone="A", doc_id="doc", text="A")]
    with Session(engine) as db:
        approved_rev = db.scalar(
            select(DistillationRevision)
            .join(
                DistillationProposal,
                DistillationProposal.proposal_id == DistillationRevision.proposal_id,
            )
            .where(DistillationProposal.status == "approved")
        )
    monkeypatch.setattr(snapshots, "verified_payload", lambda *args: {})
    view["evidence_manifest"] = [
        dict(
            entity_ref="knowledge:a", anchors=[["doc", "v"]], section_anchor="s",
            proposal_id=approved_rev.proposal_id, revision=approved_rev.revision,
            evidence_sha256=approved_rev.evidence_sha256, source_evidence_sha256="a",
        ),
        dict(
            entity_ref="metric:anchored", anchors=[["doc", "v"]], section_anchor="s",
            proposal_id=approved_rev.proposal_id, revision=approved_rev.revision,
            evidence_sha256=approved_rev.evidence_sha256, source_evidence_sha256="b",
        ),
    ]
    view["evidence"]["metric:anchored"] = dict(
        status="valid", sql_eligible=True, file_path="model.yaml",
        sources=["field:f"],
        payload={"display_name": "文档口径指标", "expression": {"sql": "sum(f)"}},
    )
    view["graph"].append(
        dict(
            id="metric:anchored", zone="C", kind="metric", sources=["field:f"],
            payload={"display_name": "文档口径指标", "expression": {"sql": "sum(f)"}},
            sql_eligible=True, reverse_refs=[],
        )
    )
    view["chunks"].append(
        dict(id="metric:anchored:0", source="metric:anchored", zone="C", text="M")
    )
    # Background topic reference must NOT propagate revocation to an executable metric.
    for node in view["graph"]:
        if node["id"] == "metric:m":
            node["sources"] = ["field:f", "knowledge:cli"]
            node["payload"]["knowledge_refs"] = [{"ref": "knowledge:cli", "purpose": "background"}]
    view["evidence"]["metric:m"]["sources"] = ["field:f", "knowledge:cli"]
    for ref in ("knowledge:a", "knowledge:cli", "knowledge:public", "knowledge:new"):
        view["topics"][ref] = {}
        view["graph"].append(dict(id=ref, zone="C", kind="knowledge", payload={}, sources=[]))
        view["chunks"].append(dict(id=ref + ":0", source=ref, zone="C", text=ref))
    with Session(engine) as db, db.begin():
        rev = db.scalar(select(DistillationRevision).filter_by(proposal_id=proposal_id))
        view["asset_reviews"] = {
            "knowledge:cli": dict(proposal_id=proposal_id, revision=rev.revision),
            "pending_metric:p": dict(proposal_id=proposal_id, revision=rev.revision),
        }
        db.add(CliEvolutionClue(
            clue_id="cli", project_id=PID, user_id=uid, release_id="origin",
            question_redacted="question", selected_option_key="1", context_json="{}",
            state="ACTIVE", consent_version=1, created_at=now,
        ))
        db.add(EvolutionRevisionSource(
            id="source", project_id=PID, proposal_id=proposal_id, revision_id=rev.revision_id,
            source_type="cli_clue", source_id="cli", evidence_role="USAGE_HINT", frozen_at=now,
        ))
    version, _ = publish(engine, uid, view)

    def read():
        return views.read_for_search(engine, settings, PID, uid, version, permission="ask:chat")

    assert len(read().vectors) == 6
    with Session(engine) as db, db.begin():
        db.add(ZoneASnapshotEvent(
            project_id=PID, doc_id="doc", version_id="v", kind="withdrawn",
            snapshot_sha256="0" * 64, created_at=now,
        ))
        db.get(CliEvolutionClue, "cli").state = "REVOKED"
    release = read()
    assert release.withdrawn_sections == {"section", "knowledge:a", "knowledge:cli"}
    assert release.manifest["mentions"] == []
    assert release.manifest["evidence_manifest"] == [
        dict(
            entity_ref="metric:anchored", anchors=[["doc", "v"]], section_anchor="s",
            proposal_id=approved_rev.proposal_id, revision=approved_rev.revision,
            evidence_sha256=approved_rev.evidence_sha256, source_evidence_sha256="b",
        )
    ]
    assert set(release.manifest["topics"]) == {"knowledge:public", "knowledge:new"}
    assert set(release.vectors) == {"knowledge:public:0", "knowledge:new:0"}
    graph_ids = {n["id"] for n in release.manifest["graph"]}
    assert not {
        "doc", "section", "knowledge:a", "knowledge:cli", "metric:anchored", "pending_metric:p",
    } & graph_ids
    # Independent metric citing revoked background topic stays available.
    assert "metric:m" in graph_ids
    metric_node = next(n for n in release.manifest["graph"] if n["id"] == "metric:m")
    assert metric_node["payload"]["knowledge_refs"] == []
    assert release.manifest["evidence"]["metric:anchored"]["sql_eligible"] is False
    assets = {ref: SimpleNamespace(kind="knowledge") for ref in view["topics"]}
    visibility.hide_topics(view, {"knowledge:new"})
    publish(engine, uid, view, current=False)
    with Session(engine) as db, db.begin():
        project = db.get(Project, PID)
        expected_restricted = {
            "knowledge:a", "knowledge:cli", "metric:anchored", "pending_metric:p",
        }
        blocks = views._runtime_blocks(db, settings, project, view, actor_user_id=uid)
        assert set(blocks) == expected_restricted
        impacts = views.runtime_impacts(db, settings, project, view, actor_user_id=uid)
        assert set(impacts) == expected_restricted
        # Commit-only previews use the proposal-level marker written on revocation.
        db.get(DistillationProposal, proposal_id).commit_error_code = "SOURCE_REVOKED"
        selected, blocked, hidden = visibility.visible_commit_topics(db, PID, "commit", assets)
        assert not blocked and hidden == {"knowledge:new", "knowledge:a", "knowledge:cli"}
        assert set(selected["topics"]) == {"knowledge:public"}
        assert visibility.visible_commit_topics(db, PID, "unpublished", assets) == (
            None, {}, set(assets),
        )
        # Rebuilt release without withdrawn doc in documents still restricts anchored metric.
        rebuilt = legacy()
        rebuilt["documents"] = {}
        rebuilt["evidence_manifest"] = [
            dict(
                entity_ref="metric:m", anchors=[["doc", "v"]], section_anchor="s",
                proposal_id=approved_rev.proposal_id, revision=approved_rev.revision,
                evidence_sha256=approved_rev.evidence_sha256, source_evidence_sha256="b",
            )
        ]
        rebuilt_blocks = views._runtime_blocks(db, settings, project, rebuilt, actor_user_id=uid)
        assert "metric:m" in rebuilt_blocks
        # runtime_impacts returns valid ImpactReason payloads accepted by root_cause_groups.
        from semantica_agent.modules.builds.usecases import root_cause_groups

        rebuilt_impacts = views.runtime_impacts(db, settings, project, rebuilt, actor_user_id=uid)
        assert "source_withdrawn" in {g.cause_code for g in root_cause_groups(rebuilt_impacts)}
    # Missing approval hides topic during read_for_search without writing to knowledge_disables.
    broken = legacy()
    broken["topics"] = {"knowledge:broken": {}}
    broken["graph"].append(
        dict(id="knowledge:broken", zone="C", kind="knowledge", payload={}, sources=[])
    )
    broken["chunks"].append(
        dict(id="knowledge:broken:0", source="knowledge:broken", zone="C", text="B")
    )
    broken["evidence_manifest"] = [
        dict(
            entity_ref="knowledge:broken", anchors=[], section_anchor="p1",
            proposal_id="missing_prop", revision=1,
            evidence_sha256="0" * 64, source_evidence_sha256="1" * 64,
        )
    ]
    broken_ver, _ = publish(engine, uid, broken, current=False)
    broken_release = views.read_for_search(
        engine, settings, PID, uid, broken_ver, permission="ask:chat"
    )
    assert "knowledge:broken" not in broken_release.manifest["topics"]
    assert "knowledge:broken:0" not in broken_release.vectors

