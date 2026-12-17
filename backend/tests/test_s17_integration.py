"""S17.13. One reviewed release across the workbench, MCP and offline consumers."""

import pytest
import yaml
from native_adp_helpers import (
    JOBS,
    MAPPING,
    MODEL,
    ONTOLOGY,
    REVIEW,
    ZONE,
    build_release,
    data,
    prepare,
)
from native_search_helpers import SALES
from test_cli_physical_confirmation import ARGS, approve, decide, items
from test_document_snapshots import kb as kb
from test_document_snapshots import publish_version
from test_eval_runs import ROOT, START, process
from test_eval_runs import URL as CASES
from test_eval_runs import approve as approve_case
from test_migration_delivery import deliver_channel
from test_native_knowledge_topics import BODY, PARA, REF, bind, commit, propose, shared, topic
from test_native_knowledge_topics import sources as sources
from test_native_scenarios_pending import GMV, files
from test_ossie_export import exported
from test_project_mcp import ACCOUNTS, account, initialize, rpc
from test_query_business_target import cli_query, plan
from test_query_business_target import queries as queries
from test_single_asset_topic_read import DOC, URL, read, search, text
from test_zone_b_publication import warehouse as warehouse


@pytest.mark.parametrize(
    "source", ["migration", "correction", "gaps", "conversation", "coldstart", "b_zone_alignment"]
)
def test_cross_document_delivery(warehouse, source, monkeypatch):
    deliver_channel(warehouse, source, monkeypatch)


def test_empty_warehouse_to_pinned_native_rollback(warehouse, sources, queries, monkeypatch):
    client = warehouse[0]
    assert data(client.get(ZONE + "/files"))["items"]["total"] == 0
    prepare(warehouse)
    span = sources("结算流程")
    changes = files(shared())
    model = next(f for f in changes if f["file_path"] == MODEL)
    model["yaml_content"] = yaml.safe_dump(model.pop("structured_doc"), allow_unicode=True)
    changes.append(topic())
    preview = data(client.post(ZONE + "/validate-batch", json=dict(files=changes)))
    assert preview["valid"], preview
    draft = propose(client, changes, bind([span]))
    assert draft["manifest_sha256"] == preview["manifest_sha256"]
    assert (
        client.post(
            ZONE + "/commits", json=dict(proposal_id=draft["proposal_id"], revision=1)
        ).status_code
        == 409
    )
    assert not data(client.get(ZONE + "/files"))["items"]["total"]
    first_commit = commit(client, draft)
    first = build_release(client)
    catalog = data(client.get(ZONE + "/published", params=dict(release_id=first)))
    assert GMV in str(catalog) and REF in str(catalog)
    for scope, paths in [
        ("bundle", {ONTOLOGY, MODEL, MAPPING}),
        ("ontology", {ONTOLOGY}),
        ("semantic", {MODEL}),
        ("mapping", {ONTOLOGY, MODEL, MAPPING}),
    ]:
        report, docs = exported(client, scope=scope)
        assert set(docs) == paths and report["release_id"] == first
    token, account_id = account(client, project="proj_dw")
    old = initialize(client, token, URL)

    def chapter(headers, anchor, line):
        hits = search(client, headers, REF, 20)
        assert "yaml_file" not in str(hits)
        hit = next(h for h in hits if h["entity_ref"] == REF and h["anchor"] == anchor)
        assert (hit["source_path"], hit["start_line"], hit["end_line"]) == (DOC, line, line)
        assert text(read(client, headers, DOC, anchor=anchor)) == PARA

    chapter(old, "p1", 3)
    ask, calls, run = queries
    path, frames = ask("GMV 多少")
    summary, confirmation = plan(frames)
    assert summary["target_refs"] == [GMV] and not calls
    key = data(client.post(path + "/execute-query", json=confirmation))["query_exec_id"]
    assert run(key) == "succeeded" and len(calls) == 1
    cli = cli_query(client, SALES)
    checked = cli("validate_sql", **ARGS)["structuredContent"]
    assert checked["valid"] and "plan_summary" not in checked
    physical = data(decide(client, items(client)[0]))
    assert cli("execute_query", **ARGS)["isError"] and len(calls) == 1
    assert data(approve(client, physical))["confirmed"]
    result = cli("execute_query", **ARGS)["structuredContent"]
    assert (
        result["request_type"] == "physical_check" and not result["target_refs"] and len(calls) == 2
    )
    evaluate_chapter(client, monkeypatch)
    intro = "本版以到账为准。"
    updated = BODY.replace(PARA, intro + "\n\n" + PARA)
    commit(client, propose(client, [topic(updated, "update")], bind([span], intro)))
    second = build_release(client)
    assert second != first
    second_path, second_frames = ask("第二版 GMV 多少")
    _, second_confirmation = plan(second_frames)
    new = initialize(client, token, URL)
    chapter(new, "p2", 5)
    chapter(old, "p1", 3)
    rollback = JOBS.removesuffix("/jobs") + "/snapshots/" + first + "/rollback"
    data(client.post(rollback, json=dict(expected_release_id=second)))
    current = data(client.get(JOBS))["current"]
    assert current["release_id"] == first and current["c_commit"] == first_commit["commit_sha"]
    restored = initialize(client, token, URL)
    chapter(restored, "p1", 3)
    chapter(new, "p2", 5)
    assert exported(client)[0]["release_id"] == first
    assert rpc(client, restored, "tools/list", url="/mcp/proj_other").status_code == 403
    assert client.delete(ACCOUNTS + "/" + account_id).is_success
    for session in (old, new, restored):
        assert rpc(client, session, "tools/list", url=URL).status_code in (401, 403)
    stale_exec = client.post(second_path + "/execute-query", json=second_confirmation)
    assert stale_exec.status_code == 409 and stale_exec.json()["code"] == "QUERY_RELEASE_CHANGED"
    assert len(calls) == 2
    fresh_path, fresh_frames = ask("本期 GMV 多少")
    _, fresh_confirmation = plan(fresh_frames)
    assert fresh_confirmation != confirmation
    executed = data(client.post(fresh_path + "/execute-query", json=fresh_confirmation))
    assert run(executed["query_exec_id"]) == "succeeded" and len(calls) == 3


def test_cli_business_metric_execution_on_native_release(warehouse, monkeypatch):
    from test_cli_execution import confirm, setup

    client, _, _, invoke, calls, _ = setup(warehouse, monkeypatch)
    confirm(client)
    result = invoke()
    assert not result["isError"], result
    output = result["structuredContent"]
    assert output["status"] == "succeeded" and output["request_type"] == "business_metric"
    assert output["target_refs"] and len(calls) == 1


def evaluate_chapter(client, monkeypatch):
    from test_chat_runs import Pi

    from semantica_agent.modules.builds import dispatch
    from semantica_agent.modules.chat import sandbox

    runtime = Pi()

    def stream(req):
        yield {"type": "ready"}
        context = yield {"type": "search"}
        assert REF in str(context["c_zone_hits"])
        yield {"type": "text", "text": "已核对。"}
        yield {"type": "completed"}

    runtime.stream = stream
    with monkeypatch.context() as patch:
        patch.setattr(sandbox, "for_gateway", lambda *args, **kwargs: runtime)
        patch.setattr(dispatch, "dispatch_job_via_celery", lambda *args: None)
        approve_case(
            client,
            dict(question="结算", references=[REF + "#p1"]),
            CASES.replace("kb_gamma", "proj_dw"),
        )
        root = ROOT.replace("kb_gamma", "proj_dw")
        rid = data(client.post(root, json=START))["run_id"]
        assert process(client) == "succeeded"
        case = data(client.get(root + "/" + rid))["items"][0]
        assert case["recall"] == 1 and any(
            row["source_path"] == DOC and row["anchor"] == "p1" for row in case["sources"]
        )


def test_mixed_input_rejected_atomically(warehouse):
    from sqlalchemy import select
    from sqlalchemy.orm import Session
    from test_zone_c_git_commit import _git_count

    from semantica_agent.modules.distillation.models import (
        DistillationProposal,
        DistillationRevision,
    )
    from semantica_agent.modules.semantics.git_repo import resolve_project_git_repo

    client = warehouse[0]
    valid_ontology = shared()[ONTOLOGY]
    settings = client.app.state.settings
    repo = resolve_project_git_repo(
        "proj_dw",
        zone_c_git_root=settings.resolved_zone_c_git_root,
        database_url=settings.database_url,
    )
    before_commits = _git_count(repo) if repo.exists() else 0
    for path, raw, marker in [
        (ONTOLOGY, yaml.safe_dump({**valid_ontology, "layer": "ontology"}), "layer"),
        (ONTOLOGY, yaml.safe_dump({**valid_ontology, "template_version": 3}), "template_version"),
        ("scenarios/x.yaml", "{}", "scenarios/x.yaml"),
        ("overrides/x.yaml", "{}", "overrides/x.yaml"),
        ("knowledge/../a.md", BODY, "knowledge/../a.md"),
        ("knowledge/air/direct.md", "# 结算\n\n[a](a_zone/raw.md)", "SEMANTIC_INVALID_MARKDOWN"),
    ]:
        response = client.post(
            REVIEW + "/proposals",
            json=dict(
                title="拒绝混入",
                files=[topic(), dict(file_path=path, operation="create", yaml_content=raw)],
            ),
        )
        assert response.status_code == 422, response.text
        body = response.json()
        assert body["code"] and marker in str(body), body
        assert data(client.get(REVIEW + "/items"))["total"] == 0
        with Session(client.app.state.engine) as db:
            assert not db.scalars(select(DistillationProposal)).all()
            assert not db.scalars(select(DistillationRevision)).all()
        assert not data(client.get(ZONE + "/files"))["drafts"]
        assert (_git_count(repo) if repo.exists() else 0) == before_commits
        assert data(client.get(JOBS))["total"] == 0


def test_knowledge_only_topic_without_warehouse(kb):
    from unittest.mock import Mock

    from sqlalchemy import event
    from test_zone_c_git_commit import _seed_user_headers

    client, settings = kb
    queries = []

    def track(conn, cursor, statement, params, context, many):
        if any(table in statement.lower() for table in ("zone_b_", "dtb_pull_batches")):
            queries.append(statement.partition(" ")[0])

    event.listen(client.app.state.engine, "before_cursor_execute", track)
    gateway = Mock(spec=[])
    client.app.state.dtb_gateway_client = gateway
    task = publish_version(client, settings)
    span = dict(doc_id=task["doc_id"], version_id=task["version_id"], start_line=2, end_line=2)
    review = REVIEW.replace("proj_dw", "proj_kb")
    zone = ZONE.replace("proj_dw", "proj_kb")
    draft = data(
        client.post(
            review + "/proposals",
            json=dict(title="独立流程", files=[topic()], topic_bindings=[bind([span])]),
        )
    )
    data(
        client.post(
            review + "/items/" + draft["proposal_id"] + "/decide",
            json=dict(
                action="approve",
                disclosure="confirmed",
                expected_revision=1,
                expected_manifest_sha256=draft["manifest_sha256"],
                expected_evidence_sha256=draft["evidence_sha256"],
            ),
        )
    )
    data(client.post(zone + "/commits", json=dict(proposal_id=draft["proposal_id"], revision=1)))
    rid = build_release(client, project="proj_kb")
    current = data(client.get(JOBS.replace("proj_dw", "proj_kb")))["current"]
    assert current["release_id"] == rid and not current["b_version"]
    results = data(
        client.post(
            "/api/v1/retrieval/proj_kb/debug-search",
            json=dict(query="结算", channels=["lexical"], zones=["C"], release_id=rid),
        )
    )
    assert REF + "#p1" in {row["ref"] for row in results["hits"]}
    assert (
        client.get(zone + "/published", params=dict(release_id=rid)).json()["code"]
        == "WAREHOUSE_REQUIRED"
    )
    page = data(
        client.get(zone + "/entities", params=dict(entity_kind="knowledge", entity_ref=REF))
    )
    assert page["items"]["total"] == 1 and page["mapping_summary"] is None
    assert page["selected_entity"]["source_file_yaml"] == BODY
    event.remove(client.app.state.engine, "before_cursor_execute", track)
    assert not gateway.mock_calls and not queries
    outsider = _seed_user_headers(settings, user_id="outside", username="outside", role_id="user")
    denied = client.get(zone + "/entities", params=dict(entity_ref=REF), headers=outsider)
    assert denied.status_code == 403 and PARA not in denied.text
