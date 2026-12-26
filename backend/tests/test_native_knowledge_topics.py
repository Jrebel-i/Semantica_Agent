"""L16-01, L16-02 and L16-16 through the same routes as the workbench."""

import json
import secrets
from hashlib import sha256

import pytest
import yaml
from native_adp_helpers import JOBS, MODEL, ONTOLOGY, REVIEW, ZONE, build_release, data, prepare
from sqlalchemy import select
from test_document_migration import _FakeDualModelClient
from test_document_snapshots import confirm, put_migration_models, stage
from test_native_adp import member, preview
from test_native_scenarios_pending import ADP, GMV, PROFIT, files, tree
from test_zone_b_publication import warehouse as warehouse
from test_zone_c_git_commit import _git_count

from semantica_agent.modules.builds.models import Build
from semantica_agent.modules.distillation.models import DistillationRevision
from semantica_agent.modules.iam.usecases import resolve_authenticated_session
from semantica_agent.modules.jobs.usecases import run_claimed_job
from semantica_agent.modules.semantics.models import ZoneCFile
from semantica_agent.modules.semantics.usecases import (
    CommitApprovedRevisionInput,
    commit_approved_revision,
)

PATH = "knowledge/air/adp_flow.md"
REF = "knowledge:air__adp_flow"
PARA = "支付与结算可能发生在不同日期。"
BODY = f"# ADP 流程\n\n{PARA}\n"


def topic(text=BODY, operation="create", path=PATH):
    return dict(file_path=path, yaml_content=text, operation=operation)


@pytest.fixture
def sources(warehouse):
    client = warehouse[0]
    client.app.state.zone_a_migration_client = _FakeDualModelClient()
    data(put_migration_models(client, api_key=secrets.token_urlsafe(30)))

    def upload(name):
        task = confirm(
            client, client.app.state.settings, stage(client, name, "proj_dw", name + ".md")
        )
        return dict(doc_id=task["doc_id"], version_id=task["version_id"], start_line=2, end_line=2)

    return upload


def bind(spans, paragraph=PARA, anchor="p1", ref=REF):
    return dict(
        knowledge_ref=ref,
        section_anchor=anchor,
        content_sha256=sha256(paragraph.encode()).hexdigest(),
        source_evidence_refs=spans,
    )


def propose(client, changes, *bindings):
    return data(
        client.post(
            REVIEW + "/proposals",
            json=dict(title="流程审校", files=changes, topic_bindings=bindings),
        )
    )


def decide(client, proposal, disclosure="confirmed"):
    return client.post(
        f"{REVIEW}/items/{proposal['proposal_id']}/decide",
        json=dict(
            action="approve",
            expected_revision=proposal["current_revision"],
            disclosure=disclosure,
            expected_manifest_sha256=proposal["manifest_sha256"],
            expected_evidence_sha256=proposal["evidence_sha256"],
        ),
    )


def commit(client, proposal):
    data(decide(client, proposal))
    return data(
        client.post(
            ZONE + "/commits",
            json=dict(proposal_id=proposal["proposal_id"], revision=proposal["current_revision"]),
        )
    )


def test_flow_only(warehouse, sources):
    client = warehouse[0]
    result = data(client.post(ZONE + "/validate-batch", json={"files": [topic()]}))
    assert result["valid"], result["issues"]
    assert result["files_summary"][0]["normalized_yaml"] == BODY
    span = sources("结算流程")
    prop = propose(client, [topic()], bind([span]))
    for disclosure in (None, "cannot_redact"):
        response = decide(client, prop, disclosure)
        assert (
            response.status_code == 409 and response.json()["code"] == "TOPIC_DISCLOSURE_REQUIRED"
        )
    commit(client, prop)
    rid = build_release(client)
    published = data(client.get(ZONE + "/published", params={"release_id": rid}))
    (entry,) = published["items"]
    assert entry["entity_ref"] == REF and entry["definition"]["markdown"] == BODY
    assert span["doc_id"] not in str(published)
    with warehouse[2]() as db:
        view = json.loads(db.scalar(select(Build.manifest).where(Build.release_id == rid)))
    manifest = view["topics"][REF]
    assert manifest["file_path"] == PATH and manifest["review_revision"] == 1
    assert manifest["content_sha256"] == sha256(BODY.encode()).hexdigest()
    (chunk,) = [c for c in view["chunks"] if c["source"] == REF]
    assert (chunk["text"], chunk["section_anchor"], chunk["start_line"], chunk["end_line"]) == (
        PARA,
        "p1",
        3,
        3,
    )
    assert manifest["sections"][0]["section_anchor"] == chunk["section_anchor"]
    assert propose(client, [topic(BODY, "update")])["proposal_id"] == prop["proposal_id"]
    assert _git_count(client.app.state.settings.resolved_zone_c_git_root / "proj_dw") == 1
    changed = propose(client, [topic(BODY.replace("ADP", "新版"), "update")], bind([span]))
    commit(client, changed)
    with warehouse[2].begin() as db:
        stored = db.scalar(select(ZoneCFile).where(ZoneCFile.file_path == PATH))
        original = stored.yaml_content
        stored.yaml_content = ""
    assert not client.post(JOBS, json={"mode": "full", "trigger_reason": "正文缺失"}).is_success
    assert data(client.get(JOBS))["current"]["release_id"] == rid
    with warehouse[2].begin() as db:
        db.scalar(select(ZoneCFile).where(ZoneCFile.file_path == PATH)).yaml_content = original
    job = data(client.post(JOBS, json={"mode": "full", "trigger_reason": "复核"}))["job_id"]
    with warehouse[2].begin() as db:
        row = db.scalar(
            select(DistillationRevision).where(
                DistillationRevision.proposal_id == changed["proposal_id"]
            )
        )
        impact = json.loads(row.impact_summary_json)
        impact["topic_evidence"][0]["source_evidence_refs"] = []
        row.impact_summary_json = json.dumps(impact)
    assert (
        run_claimed_job(client.app.state.engine, job, settings=client.app.state.settings)
        == "failed"
    )
    assert data(client.get(JOBS))["current"]["release_id"] == rid
    assert published["evidence_base_sha256"]
    assert data(client.get(ZONE + "/published", params={"release_id": rid})) == {
        **published,
        "evidence_base_sha256": None,
    }


def test_markdown_lines_and_source_boundaries(monkeypatch):
    def reject(*args, **kwargs):
        pytest.fail("Markdown entered YAML parser")

    monkeypatch.setattr(yaml, "load_all", reject)
    raw = "# 流程\r\n\r\n## 结算\r\n核对日期\r\n检查币种\r\n\r\n### 例外\r\n退款跨期。"
    result = preview({PATH: raw})
    assert result.valid and result.prepared_files[0].yaml_content == raw
    first, last = result.prepared_files[0].structured_doc["sections"]
    assert first["heading_path"] == ["流程", "结算"]
    assert (first["start_line"], first["end_line"]) == (4, 5)
    assert last["heading_path"] == ["流程", "结算", "例外"] and last["start_line"] == 8


def shared(ref=REF):
    docs = tree()
    root = docs[ONTOLOGY]["annotations"]["semantica"]
    for item in [
        root["scenarios"][0],
        root["pending_metrics"][0],
        docs[ONTOLOGY]["ontology"][0]["annotations"]["semantica"],
        docs[MODEL]["datasets"][0]["metrics"][0]["nonportable_extensions"][0]["data"],
    ]:
        item["knowledge_refs"] = [
            dict(ref=ref, purpose="background" if item["ref"] == ADP else "explanation")
        ]
    return docs


def test_shared_atomic_recovery(warehouse, sources):
    client = warehouse[0]
    prepare(warehouse)
    spans = [sources(name) for name in ["看板用途", "指标字典", "结算说明"]]
    prop = propose(client, [*files(shared()), topic()], bind(spans))
    pid = prop["proposal_id"]
    url = f"{REVIEW}/items/{pid}/revisions/1/topic-sources"
    review = data(client.get(url))[0]
    assert [s["excerpt"][-4:] for s in review["source_evidence_refs"]] == [
        "看板用途",
        "指标字典",
        "结算说明",
    ]
    assert all(s["section_id"] and s["parser_version"] for s in review["source_evidence_refs"])
    assert (
        client.get(url, headers=member(warehouse, "reader", "knowledge:assets")).status_code == 403
    )
    data(decide(client, prop))
    state = client.app.state
    actor = resolve_authenticated_session(
        state.engine, state.settings, client.headers["Authorization"].split()[1]
    )

    def interrupt(_):
        raise RuntimeError("after git")

    with pytest.raises(RuntimeError, match="after git"):
        commit_approved_revision(
            state.engine,
            "proj_dw",
            CommitApprovedRevisionInput(proposal_id=pid, revision=1),
            actor=actor,
            request_id="crash",
            zone_c_git_root=state.settings.resolved_zone_c_git_root,
            after_git_commit_hook=interrupt,
        )
    assert data(client.post(ZONE + "/commits/reconcile", json=dict(proposal_id=pid, revision=1)))[
        "recovered_from_git"
    ]
    assert _git_count(state.settings.resolved_zone_c_git_root / "proj_dw") == 1
    rid = build_release(client)
    entries = data(client.get(ZONE + "/published", params=dict(release_id=rid)))["items"]
    assert all(s["doc_id"] not in str(entries) for s in spans)
    assets = {e["entity_ref"]: e["definition"] for e in entries}
    for key in (ADP, GMV, PROFIT):
        assert assets[key]["knowledge_refs"][0]["ref"] == REF
    entity = data(client.get(ZONE + "/entities", params=dict(entity_ref=REF)))["selected_entity"]
    catalog = data(client.get(ZONE + "/entities/scenarios", params={"target_ref": REF}))
    (scene,) = catalog["items"]["items"]
    assert scene["ref"] == ADP and scene["knowledge_refs"] == [dict(ref=REF, purpose="background")]
    assert scene["overview"][0]["sql_eligible"]
    assert len(entity["reverse_references"]) == 4
    move = [dict(operation="delete", file_path=PATH), topic(path="knowledge/air/new_flow.md")]
    assert not data(client.post(ZONE + "/validate-batch", json={"files": move}))["valid"]
    new = "knowledge:air__new_flow"
    changes = [f for f in files(shared(new), "update") if f["file_path"] in (MODEL, ONTOLOGY)]
    commit(client, propose(client, move + changes, bind(spans, ref=new)))
    build_release(client)
    assert REF not in str(data(client.get(ZONE + "/published")))


def test_relocation(warehouse, sources):
    client = warehouse[0]
    span = sources("结算流程")
    commit(client, propose(client, [topic()], bind([span])))
    intro = "先确认交易日期。"
    updated = BODY.replace(PARA, intro + "\n\n" + PARA)
    proposal = propose(client, [topic(updated, "update")], bind([span], intro))
    first, second = proposal["impact_summary"]["topic_evidence"]
    assert first["section_anchor"] != second["section_anchor"]
    assert second["start_line"] == second["end_line"] == 5
    assert second["source_evidence_refs"][0]["doc_id"] == span["doc_id"]
    commit(client, proposal)
    for changed in ("当天结算。", PARA + "\n\n" + PARA, "支付\n\n结算"):
        prop = propose(client, [topic(updated.replace(PARA, changed), "update")])
        rows = prop["impact_summary"]["topic_evidence"]
        assert not rows[0]["needs_rebind"] and all(r["needs_rebind"] for r in rows[1:])
        assert decide(client, prop).status_code == 409
    response = client.patch(
        f"{REVIEW}/items/{prop['proposal_id']}/draft",
        json=dict(
            expected_revision=1,
            topic_bindings=[bind([span], "支付", "p2"), bind([span], "结算", "p3")],
        ),
    )
    rebound = data(response)
    assert all(r["review_revision"] == 2 for r in rebound["impact_summary"]["topic_evidence"])
    commit(client, rebound)


@pytest.mark.parametrize(
    "body",
    [
        "无标题",
        "# 只有标题",
        "---\nkey: true\n---\n" + BODY,
        *[
            BODY + x
            for x in [
                "<script>x</script>",
                "<IMG src=//x>",
                "<iframe>",
                "<link>",
                "onclick=run()",
                "![](//site)",
                "\x00",
                "a_zone/raw",
                "doc_private",
                "zone%5fa%2fraw",
                "[原文](https://x)",
            ]
        ],
    ],
)
def test_inert(body):
    assert not preview({PATH: body}).valid


@pytest.mark.parametrize(
    "path",
    [
        "knowledge/Air/a.md",
        "knowledge/a__b/x.md",
        "knowledge/a/x__y.md",
        "knowledge/../x.md",
        "knowledge/air/1.md",
        "knowledge/air/x/y.md",
    ],
)
def test_path(path):
    assert not preview({path: BODY}).valid


@pytest.mark.parametrize(
    "ref", ["knowledge:air__missing", "../air.md", "https://site", "doc_source", REF]
)
def test_closed_refs(ref):
    docs = shared(ref)
    if ref == REF:
        docs[ONTOLOGY]["annotations"]["semantica"]["scenarios"][0]["knowledge_refs"] *= 2
    raw = {path: yaml.safe_dump(doc) for path, doc in docs.items()}
    assert not preview({**raw, PATH: BODY}).valid


@pytest.mark.parametrize(
    "para",
    ("核对 metadata: 口径字段后再确认。", "请检查 metadata: 字段。", "按业务口径核对 metadata:。"),
)
def test_topic_prose_allows_metadata_and_single_draft_no_change_and_empty_delete(
    warehouse, sources, monkeypatch, para
):
    from semantica_agent.modules.distillation import usecases as distill_uc
    from semantica_agent.modules.semantics.topics import parse_topic

    client = warehouse[0]
    prose = f"# 结算说明\n\n{para}\n"
    parsed = parse_topic(PATH, prose)
    assert parsed["display_name"] == "结算说明"

    bindings = [bind([sources("meta_flow")], paragraph=para)]
    proposal = data(
        client.post(
            REVIEW + "/proposals",
            json=dict(
                title="纯专题发布",
                files=[topic(prose)],
                topic_bindings=bindings,
            ),
        )
    )
    # Concurrent revocation of knowledge:assets blocks topic_bindings PATCH.
    orig_lock = distill_uc.lock_revision_actor

    def revoke_assets(session, pid, actor, permission):
        locked = orig_lock(session, pid, actor, permission)
        user = locked.user.model_copy(
            update={
                "permissions": [
                    p
                    for p in locked.user.permissions
                    if p not in {"admin:platform", "knowledge:assets"}
                ]
            }
        )
        projects = [
            {
                **proj,
                "effective_permissions": [
                    p for p in proj.get("effective_permissions", []) if p != "knowledge:assets"
                ],
            }
            for proj in locked.authorized_projects
        ]
        return locked.model_copy(update={"user": user, "authorized_projects": projects})

    path = f"{REVIEW}/items/{proposal['proposal_id']}"
    replacement = [bind([sources("other_flow")], paragraph=para)]
    with monkeypatch.context() as mp:
        mp.setattr(distill_uc, "lock_revision_actor", revoke_assets)
        for change in (bindings, replacement):
            revoked = client.patch(
                path + "/draft", json=dict(expected_revision=1, topic_bindings=change)
            )
            assert revoked.status_code == 403
            current = data(client.get(path))
            for key in ("current_revision", "files", "evidence_sha256", "impact_summary"):
                assert current[key] == proposal[key]

    commit(client, proposal)
    first_release = build_release(client)
    assert any(
        item["entity_ref"] == REF
        for item in data(client.get(ZONE + "/published", params={"release_id": first_release}))[
            "items"
        ]
    )
    # Single-file /zone-c/drafts rejects unchanged topic body with 409 TOPIC_NO_CHANGE.
    dup = client.post(
        ZONE + "/drafts",
        json=dict(file_path=PATH, operation="update", yaml_content=prose),
    )
    assert dup.status_code == 409 and dup.json()["code"] == "TOPIC_NO_CHANGE"

    # Deleting the last topic in a pure-topic warehouse project builds cleanly to empty tree.
    delete_prop = data(
        client.post(
            REVIEW + "/proposals",
            json=dict(
                title="下线最后专题",
                files=[dict(file_path=PATH, operation="delete")],
            ),
        )
    )
    commit(client, delete_prop)
    second_release = build_release(client)
    assert second_release != first_release
    assert (
        data(client.get(ZONE + "/published", params={"release_id": second_release}))["items"] == []
    )
