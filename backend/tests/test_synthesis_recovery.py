"""A three-document rule set must survive the gap between Git and SQL writeback."""

import pytest
from test_build_incremental import URL, execute
from test_document_snapshots import kb as kb
from test_semantic_pipeline import Local, prepare
from test_snapshot_approval import QUEUE, approve
from test_synthesis_checkpoints import dispatch
from test_synthesis_preview import data
from test_zone_c_git_commit import _git_count

from semantica_agent.modules.builds.events import drain
from semantica_agent.modules.distillation.semantic_pipeline import analyze
from semantica_agent.modules.iam.usecases import resolve_authenticated_session
from semantica_agent.modules.semantics.git_repo import resolve_project_git_repo
from semantica_agent.modules.semantics.usecases import (
    CommitApprovedRevisionInput,
    commit_approved_revision,
)

# Source role, statement label and model response group for each uploaded document.
SUPPLEMENTS = {
    "出票渠道": ("enum_dict", "enum", "filters_and_exclusions"),
    "截止时间": ("boundary_patch", "boundary", "exceptions_and_boundaries"),
}


class ComplementaryRules(Local):
    def complete(self, **kwargs):
        result = super().complete(**kwargs)
        definitions = result["core_definitions"]
        for claim in definitions.copy():
            for marker, (_, kind, group) in SUPPLEMENTS.items():
                if marker in claim["quote"]:
                    definitions.remove(claim)
                    claim["rule"]["statement_type"] = kind
                    if kind == "boundary":
                        claim["rule"]["conditions"] = ["截止时间为当日结束"]
                    result[group].append(claim)
        return result


def test_three_sources_reconcile_one_commit_and_one_publication(kb):
    client, settings = kb
    fake = client.app.state.zone_a_migration_client
    original = fake.generate_structured_candidates
    roles = iter([("primary_def", "定义"), *(s[:2] for s in SUPPLEMENTS.values())])

    def generate(**kwargs):
        result = original(**kwargs)
        mention = result["mentions"][0]
        mention["mention_role"], mention["statement_type"] = next(roles)
        return result

    fake.generate_structured_candidates = generate
    engine, _, run = prepare(
        kb, 3, tails=["按订单统计。", "出票渠道为直营网点。", "截止时间为当日结束。"]
    )
    job = dispatch(client, run, "three")
    model = ComplementaryRules()
    result = analyze(engine, settings, run.run_id, client=model, job=job)
    assert len(model.requests) == 2 and result.revision == 1
    item = data(client.get(QUEUE + "/items/" + result.proposal_id))
    assert len(item["evidence_items"]) == 3
    (file,) = item["files"]
    document = file["structured_doc"]
    (concept,) = document["ontology"]
    rules = document["annotations"]["semantica"]["rules"]
    assert len(rules) == 3
    assert {r["ref"] for r in rules} == {e["target_ref"] for e in item["evidence_items"]}
    assert data(approve(client, item))["commit_status"] == "queued"

    target = dict(proposal_id=result.proposal_id, revision=1)
    actor = resolve_authenticated_session(
        engine, settings, client.headers["Authorization"].split()[1]
    )
    root = settings.resolved_zone_c_git_root
    repo = resolve_project_git_repo(
        "proj_kb", zone_c_git_root=root, database_url=settings.database_url
    )

    def interrupt(_sha):
        raise RuntimeError("after Git")

    with pytest.raises(RuntimeError, match="after Git"):
        commit_approved_revision(
            engine,
            "proj_kb",
            CommitApprovedRevisionInput(**target),
            actor=actor,
            request_id="three",
            zone_c_git_root=root,
            after_git_commit_hook=interrupt,
        )
    assert _git_count(repo) == 1
    route = "/api/v1/knowledge/proj_kb/zone-c/commits"
    recovered = data(client.post(route + "/reconcile", json=target))
    assert recovered["recovered_from_git"]
    # Each pair of consecutive commit/reconcile operations must preserve the first write.
    reconcile = route + "/reconcile"
    for endpoint in (route, route, reconcile, reconcile, route):
        replay = data(client.post(endpoint, json=target))
        assert replay["build_job_id"] == recovered["build_job_id"]
        assert replay["commit_sha"] == recovered["commit_sha"] and _git_count(repo) == 1
    drain(engine, settings)
    jobs = data(client.get(URL))
    assert jobs["active_job_id"] == recovered["build_job_id"]
    execute(client, jobs["active_job_id"])
    drain(engine, settings)
    after = data(client.get(URL))
    assert after["total"] == 2 and not after["active_job_id"]
    assert after["current"]["c_commit"] == recovered["commit_sha"]
    assert after["current"]["release_id"] != jobs["current"]["release_id"]

    def search(release):
        return data(
            client.post(
                "/api/v1/retrieval/proj_kb/debug-search",
                json=dict(
                    query="有效订单",
                    release_id=release,
                    channels=["lexical"],
                    zones=["C"],
                    rerank_enabled=False,
                ),
            )
        )

    assert not search(jobs["current"]["release_id"])["hits"]
    published = search(after["current"]["release_id"])
    assert published["release_id"] == after["current"]["release_id"]
    assert concept["annotations"]["semantica"]["ref"] in {hit["ref"] for hit in published["hits"]}
    assert all(not hit["sql_eligible"] for hit in published["hits"])
