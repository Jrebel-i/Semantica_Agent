import json

import pytest
from native_adp_helpers import JOBS, ZONE, build_release, data, native_files, prepare
from sqlalchemy import delete, select
from test_document_snapshots import kb as kb
from test_native_adp import member
from test_native_knowledge_topics import REF, bind, commit, propose, topic
from test_native_knowledge_topics import sources as sources
from test_zone_b_publication import warehouse as warehouse

from semantica_agent.modules.builds.models import Build
from semantica_agent.modules.builds.views import read_for_search
from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.projects.models import ProjectMember

GMV = "metric:air__gmv"


def search(warehouse, rid):
    state = warehouse[0].app.state
    with warehouse[2]() as db:
        job = db.scalar(select(Build.job_id).where(Build.release_id == rid))
        uid = db.get(BackgroundJob, job).user_id
    return read_for_search(
        state.engine, state.settings, "proj_dw", uid, rid, permission="ask:chat"
    ).manifest


def test_pure_knowledge_history_retains_issued_anchor(kb):
    from types import SimpleNamespace

    from test_build_incremental import URL, execute, submit
    from test_document_snapshots import ZONE as A_ZONE
    from test_document_snapshots import publish_version

    from semantica_agent.db.engine import create_session_factory
    from semantica_agent.modules.chat.journal import visible_events
    from semantica_agent.modules.chat.models import RunEvent

    client, settings = kb
    doc = publish_version(client, settings)["doc_id"]
    execute(client, submit(client, "full"))
    rid = data(client.get(URL))["current"]["release_id"]
    data(client.patch(f"{A_ZONE}/documents/{doc}/flags", json={"is_deprecated": True}))
    with create_session_factory(client.app.state.engine)() as db:
        run = SimpleNamespace(project_id="proj_kb", release_id=rid)
        event = RunEvent(event="tool.result", data={"citations": [{"doc_id": doc}]})
        assert visible_events(db, run, [event], settings=settings)[0].data["citations"] == [
            {"doc_id": doc}
        ]


def test_member_then_project_withdrawal(warehouse, sources):
    client = warehouse[0]
    prepare(warehouse)
    span = sources("结算流程")
    commit(client, propose(client, [*native_files(), topic()], bind([span])))
    rid = build_release(client)
    from test_project_mcp import ACCOUNTS, account, initialize, rpc

    auth, account_id = account(client, project="proj_dw")
    session = initialize(client, auth, url="/mcp/proj_dw")
    assert client.delete(ACCOUNTS + "/" + account_id).is_success
    assert rpc(client, session, "tools/list", url="/mcp/proj_dw").status_code == 401
    headers = member(warehouse, "reader126", "knowledge:assets")
    path = ZONE + "/published?release_id=" + rid
    assert REF in str(data(client.get(path, headers=headers)))
    with warehouse[2].begin() as db:
        db.execute(delete(ProjectMember).where(ProjectMember.user_id == "usr_reader126"))
    assert client.get(path, headers=headers).status_code == 403
    assert REF in str(data(client.get(path)))
    assert REF in search(warehouse, rid)["topics"]
    from test_native_knowledge_topics import BODY

    commit(client, propose(client, [topic(BODY.replace("ADP", "新版"), "update")], bind([span])))
    latest = build_release(client)
    assert "新版" in str(data(client.get(ZONE + "/published")))
    assert "新版" not in str(data(client.get(path)))
    data(
        client.patch(
            "/api/v1/knowledge/proj_dw/zone-a/documents/" + span["doc_id"] + "/flags",
            json={"is_deprecated": True},
        )
    )
    view = search(warehouse, rid)
    assert view["evidence"][GMV]["sql_eligible"]
    assert REF not in view["topics"]
    assert all(c["source"] != REF for c in view["chunks"])
    assert REF not in json.dumps(data(client.get(path)))
    assert GMV in str(data(client.get(path)))
    assert data(client.get(JOBS))["current"]["release_id"] == latest
    assert REF not in str(data(client.get(ZONE + "/published")))
    rollback = JOBS.removesuffix("/jobs") + "/snapshots/" + rid + "/rollback"
    assert REF in data(client.get(rollback))["disabled"]
    data(client.post(rollback, json=dict(expected_release_id=latest)))
    assert REF not in str(data(client.get(ZONE + "/published")))
    assert client.get(path, headers=headers).status_code == 403
    from types import SimpleNamespace

    from semantica_agent.modules.builds.views import current_for_export
    from semantica_agent.modules.chat.journal import visible_events
    from semantica_agent.modules.chat.models import RunEvent

    with warehouse[2]() as db:
        run = SimpleNamespace(project_id="proj_dw", release_id=rid)
        event = RunEvent(
            event="tool.result",
            data={
                "citations": [
                    {"ref": REF, "excerpt": "结算流程"},
                    {"ref": GMV},
                    {"doc_id": span["doc_id"]},
                ]
            },
        )
        assert visible_events(db, run, [event], settings=client.app.state.settings)[0].data[
            "citations"
        ] == [{"ref": GMV}]
        uid = db.get(
            BackgroundJob, db.scalar(select(Build.job_id).where(Build.release_id == rid))
        ).user_id
    state = client.app.state
    export = current_for_export(state.engine, state.settings, "proj_dw", user_id=uid, expected=rid)
    assert REF not in str(export.manifest["graph"]) and REF not in export.manifest["quarantine"]
    assert REF in export.withdrawn_sections
    assert data(client.get(JOBS))["impacts"][0]["causes"][0]["cause_code"] == "source_withdrawn"


@pytest.mark.parametrize("missing", [None, 0, 1])
def test_damaged_evidence_suppresses_all_paragraphs(warehouse, sources, missing):
    from test_native_knowledge_topics import BODY

    from semantica_agent.modules.distillation.models import DistillationRevision

    client = warehouse[0]
    span = sources("结算")
    replacement = sources("重审")
    prop = propose(
        client, [topic(BODY + "\n其他说明。\n")], bind([span]), bind([span], "其他说明。", "p2")
    )
    commit(client, prop)
    rid = build_release(client)
    assert len([c for c in search(warehouse, rid)["chunks"] if c["source"] == REF]) == 2
    with warehouse[2].begin() as db:
        row = db.scalar(select(DistillationRevision).filter_by(proposal_id=prop["proposal_id"]))
        original = row.impact_summary_json
        impact = json.loads(original) if missing is not None else {}
        if missing is not None:
            impact["topic_evidence"].pop(missing)
        row.impact_summary_json = json.dumps(impact)
    damaged = search(warehouse, rid)
    assert REF not in damaged["topics"] and not any(c["source"] == REF for c in damaged["chunks"])
    with warehouse[2].begin() as db:
        row = db.scalar(select(DistillationRevision).filter_by(proposal_id=prop["proposal_id"]))
        row.impact_summary_json = original
    assert REF not in search(warehouse, rid)["topics"]
    assert data(client.get(JOBS))["impacts"][0]["causes"][0]["cause_code"] == "evidence_damaged"
    from test_evidence_only_release import approve, run

    approve(
        client,
        propose(
            client,
            [topic(BODY + "\n其他说明。\n", "update")],
            bind([replacement]),
            bind([replacement], "其他说明。", "p2"),
        ),
    )
    latest = run(client)
    assert REF in search(warehouse, latest)["topics"]
    assert REF not in search(warehouse, rid)["topics"]


def test_commit_reads_check_every_evidence_release(warehouse, sources):
    from test_evidence_only_release import approve, read, run
    from test_native_knowledge_topics import PARA, files, shared

    client = warehouse[0]
    prepare(warehouse)
    a, b = sources("旧规范"), sources("新规范")
    commit(client, propose(client, [*files(shared()), topic()], bind([a])))
    old = build_release(client)
    sha = read(client, old)["commit_sha"]
    approve(client, propose(client, [topic(operation="update")], bind([b])))
    latest = run(client)
    assert read(client, latest)["commit_sha"] == sha

    def browse(path):
        return str(data(client.get(ZONE + path, params={"commit_sha": sha})))

    assert PARA in browse("/mapping-ledger")
    assert REF in browse("/entities/scenarios")
    data(
        client.patch(
            "/api/v1/knowledge/proj_dw/zone-a/documents/" + a["doc_id"] + "/flags",
            json={"is_deprecated": True},
        )
    )
    from test_native_knowledge_topics import BODY

    for advance in (False, True):
        if advance:
            commit(
                client, propose(client, [topic(BODY.replace("ADP", "修订后"), "update")], bind([b]))
            )
            assert read(client, build_release(client))["commit_sha"] != sha
        ledger = browse("/mapping-ledger")
        assert PARA not in ledger and REF not in ledger
        assert REF not in browse("/entities/scenarios")
        assert PARA in str(read(client, latest)) and PARA not in str(read(client, old))
    assert "修订后" in str(data(client.get(ZONE + "/mapping-ledger")))


def test_approval_snapshot_checks_each_revision_and_rereads_external_bytes(warehouse, sources):
    from sqlalchemy import event

    from semantica_agent.modules.builds.impacts import impact_snapshot
    from semantica_agent.modules.builds.policy import baseline
    from semantica_agent.modules.builds.visibility import source_failures

    client, _, factory, _ = warehouse
    engine = client.app.state.engine
    prepare(warehouse)
    span = sources("规范")
    commit(client, propose(client, [*native_files(), topic()], bind([span])))
    rid = build_release(client)
    with factory() as db:
        view = baseline(db, "proj_dw", rid)
    row = next(r for r in view["evidence_manifest"] if r["entity_ref"] == REF)
    digest = view["documents"][span["doc_id"]]["snapshot_sha256"]
    blob = client.app.state.settings.resolved_zone_a_snapshot_root / digest / "payload.json"
    statements = []

    def count(conn, cursor, sql, *args):
        if sql.startswith("SELECT"):
            statements.append(sql)

    with impact_snapshot(engine) as db:

        def check(project="proj_dw", **changes):
            release = dict(view, project_id=project, evidence_manifest=[dict(row, **changes)])
            return source_failures(db, release, online_recall=True)

        event.listen(engine, "before_cursor_execute", count)
        try:
            assert not check()
            first = len(statements)
            assert first > 0
            for rev in (True, 1.0, row["revision"] + 1):
                assert check(revision=rev) == {REF: {("evidence_damaged", row["evidence_sha256"])}}
            assert check(evidence_sha256="bad") == {REF: {("evidence_damaged", "bad")}}
            original = blob.rename(blob.with_suffix(".saved"))
            try:
                assert check() == {REF: {("evidence_damaged", row["source_evidence_sha256"])}}
            finally:
                original.replace(blob)
            assert not check()
            assert len(statements) == first
            for change in ({"project": "other"}, {"proposal_id": "unapproved"}):
                assert ("evidence_damaged", row["evidence_sha256"]) in check(**change)[REF]
            assert not check()
        finally:
            event.remove(engine, "before_cursor_execute", count)


@pytest.mark.parametrize("reader", ("ledger", "ledger_hidden", "scenarios", "jobs", "review"))
@pytest.mark.parametrize("corrupt", (b"{}", b"", b'{"version":"other"}'))
def test_snapshot_damage_detected_by_ledger_survives_restore(warehouse, sources, corrupt, reader):
    from native_adp_helpers import REVIEW
    from test_native_knowledge_topics import PARA

    client = warehouse[0]
    prepare(warehouse)
    span = sources("规范")
    proposal = propose(client, [*native_files(), topic()], bind([span]))
    commit(client, proposal)
    rid = build_release(client)
    view = search(warehouse, rid)
    assert REF in view["topics"]
    item = f"{REVIEW}/items/{proposal['proposal_id']}"
    if reader == "review":
        assert data(client.get(item))["delivery"]["effective"]
    digest = view["documents"][span["doc_id"]]["snapshot_sha256"]
    path = client.app.state.settings.resolved_zone_a_snapshot_root / digest / "payload.json"
    original = path.rename(path.with_suffix(".saved"))
    try:
        path.write_bytes(corrupt)
        if reader == "ledger":
            assert PARA not in str(data(client.get(ZONE + "/mapping-ledger")))
        elif reader == "ledger_hidden":
            reply = client.get(ZONE + "/mapping-ledger", params={"entity_ref": REF})
            assert reply.status_code == 404 and reply.json()["code"] == "MAPPING_NOT_FOUND"
        elif reader == "scenarios":
            assert REF not in str(data(client.get(ZONE + "/entities/scenarios")))
        elif reader == "review":
            assert not data(client.get(item))["delivery"]["effective"]
        else:
            assert data(client.get(JOBS))["impacts"][0]["status"] == "hidden"
    finally:
        original.replace(path)
    assert REF not in search(warehouse, rid)["topics"]
    assert data(client.get(JOBS))["impacts"][0]["status"] == "hidden"


@pytest.mark.parametrize("reader", ("history", "replay", "stop", "preview", "confirm", "unrelated"))
@pytest.mark.parametrize("corrupt", (b"", b"{}"))
def test_chat_first_observer_keeps_damaged_topic_hidden(warehouse, sources, reader, corrupt):
    from native_query_helpers import chat_path
    from test_chat_runs import BODY, events
    from test_native_knowledge_topics import files, shared

    def stream(request):
        yield {"type": "ready"}
        yield {"type": "search"}
        yield {"type": "text", "text": "已核对。"}
        yield {"type": "completed"}

    def refs(frames):
        return {c["ref"] for f in frames for c in f.get("data", f).get("citations", [])}

    client = warehouse[0]
    prepare(warehouse)
    span = sources("结算流程")
    assets = native_files() if reader == "unrelated" else files(shared())
    commit(client, propose(client, [*assets, topic()], bind([span])))
    rid = build_release(client)
    digest = search(warehouse, rid)["documents"][span["doc_id"]]["snapshot_sha256"]
    blob = client.app.state.settings.resolved_zone_a_snapshot_root / digest / "payload.json"
    path = chat_path(client)
    client.app.state.chat_sandbox.stream = stream

    def send(key, question):
        body = dict(BODY, content=question, dialect="Doris", client_request_id=key)
        return events(client.post(path + "/messages", json=body))

    if reader == "unrelated":
        assert REF in refs(send("topic", REF))
    frames = send("metric", GMV)
    assert (REF in refs(frames)) == (reader != "unrelated")
    run = frames[0]["run_id"]
    message = dict(message_id=frames[0]["message_id"])
    preview = path + "/share-preview"
    healthy = data(client.post(preview, json=message))
    original = blob.rename(blob.with_suffix(".saved"))
    try:
        blob.write_bytes(corrupt)
        if reader == "history":
            assert REF not in refs(data(client.get(path))["runs"][0]["events"])
        elif reader == "replay":
            assert REF not in refs(events(client.get(f"{path}/runs/{run}/events")))
        elif reader == "stop":
            assert REF not in refs(
                data(client.post(path + "/stop", json={"run_id": run}))["events"]
            )
        elif reader == "unrelated":
            assert data(client.post(preview, json=message)) == healthy
        elif reader == "preview":
            reply = client.post(preview, json=message)
            assert reply.status_code == 422 and reply.json()["code"] == "CHAT_SHARE_UNSAFE"
        else:
            share = dict(message, expires_days=7, preview_digest=healthy["preview_digest"])
            reply = client.patch(path, json={"share": share})
            assert reply.status_code == 409 and reply.json()["code"] == "CHAT_SHARE_PREVIEW_STALE"
    finally:
        original.replace(blob)
    # Only the first request saw corrupt bytes. Later readers cannot rediscover the damage.
    chat = data(client.get(path))
    assert not chat["shares"]
    assert GMV in refs(chat["runs"][-1]["events"])
    assert not any(REF in refs(run["events"]) for run in chat["runs"])
    impacts = data(client.get(JOBS))["impacts"]
    assert any(
        row["ref"] == REF
        and row["status"] == "hidden"
        and cause["cause_code"] == "evidence_damaged"
        for row in impacts
        for cause in row["causes"]
    )


def test_unverified_current_impact(warehouse):
    client = warehouse[0]
    prepare(warehouse)
    commit(client, propose(client, native_files()))
    rid = build_release(client)
    for manifest in ("{}", '{"chunks":[]}', '{"evidence_manifest":[]}'):
        with warehouse[2].begin() as db:
            db.scalar(select(Build).filter_by(release_id=rid)).manifest = manifest
        assert data(client.get(JOBS))["impacts_verified"] is False


def test_dependency_and_replacement_cycles(warehouse):
    from semantica_agent.modules.builds.impacts import active_blocks

    left, right, child = "metric:air__a", "metric:air__b", "metric:air__c"
    for dependency in ({"deprecated": {"replacement_ref": right}}, {"depends_on_metrics": [right]}):
        view = dict(
            project_id="proj_dw",
            c_commit="review",
            b_version="b",
            evidence={
                ref: dict(sources=[], payload=value)
                for ref, value in [
                    (left, dependency),
                    (right, {"depends_on_metrics": [left]}),
                    (child, {"expression_dependencies": [left]}),
                    (GMV, {}),
                ]
            },
        )
        with warehouse[2]() as db:
            assert set(active_blocks(db, view, {})) == {left, right, child}


def test_deprecated_and_refund_exception_need_separate_reviews(warehouse):
    from native_adp_helpers import MODEL, REVIEW
    from test_native_scoped_metrics import documents, extension, files

    from semantica_agent.modules.query.validation import validate

    client = warehouse[0]
    prepare(warehouse)
    docs = documents()
    initial = propose(client, files(docs))
    commit(client, initial)
    old = build_release(client)

    def decision(release, prop, code, key=None):
        return data(
            client.post(
                f"{REVIEW}/items/{prop['proposal_id']}/metric-impact",
                json=dict(
                    release_id=release,
                    ref=GMV,
                    revision=1,
                    evidence_sha256=prop["evidence_sha256"],
                    cause_code=code,
                    recovery_for=key,
                ),
            )
        )

    deprecated = decision(old, initial, "deprecated")
    refund = decision(old, initial, "missing_exception")
    assert not search(warehouse, old)["evidence"][GMV]["sql_eligible"]
    model = docs[MODEL]
    metric = model["datasets"][0]["metrics"][0]
    extension(metric)["required_filters"] = ["pay_amount > 0"]
    metric["description"] = "排除退款和零支付订单。"
    fixed = propose(client, [dict(file_path=MODEL, operation="update", structured_doc=model)])
    commit(client, fixed)
    decision(old, fixed, "missing_exception", refund)
    partial = build_release(client)
    assert not search(warehouse, partial)["evidence"][GMV]["sql_eligible"]
    (impact,) = data(client.get(JOBS))["impacts"]
    assert [i["id"] for i in impact["causes"] if not i["recovery_basis"]] == [deprecated]
    decision(partial, fixed, "deprecated", deprecated)
    latest = build_release(client)
    view = search(warehouse, latest)
    sql = "SELECT SUM(paid_cny) FROM hive.air_dw.eligible_orders"
    assert not validate(view, sql, "Doris", {GMV})[0]["valid"]
    assert validate(view, sql + " WHERE paid_cny > 0", "Doris", {GMV})[0]["valid"]
    assert not search(warehouse, old)["evidence"][GMV]["sql_eligible"]


def test_new_conflict_does_not_poison_older_formula(warehouse):
    from native_adp_helpers import MODEL, REVIEW
    from test_native_scoped_metrics import TOTAL, derived, files, prepare_tables

    client = warehouse[0]
    prepare_tables(warehouse, routes=True)
    docs = derived()
    commit(client, propose(client, files(docs)))
    old = build_release(client)
    model = docs[MODEL]
    model["datasets"][0]["metrics"][1]["expression"]["sql"] = "SUM(pay_amount) - SUM(cost) * 2"
    prop = propose(client, [dict(operation="update", file_path=MODEL, structured_doc=model)])
    commit(client, prop)
    latest = build_release(client)
    profit = "metric:air__profit"
    data(
        client.post(
            f"{REVIEW}/items/{prop['proposal_id']}/metric-impact",
            json=dict(
                release_id=latest,
                ref=profit,
                cause_code="business_conflict",
                revision=1,
                evidence_sha256=prop["evidence_sha256"],
            ),
        )
    )
    for rid, allowed in ((latest, False), (old, True)):
        view = search(warehouse, rid)
        for ref in (profit, TOTAL):
            assert view["evidence"][ref]["sql_eligible"] is allowed


def test_two_missing_columns_recover_in_separate_releases(warehouse):
    from native_adp_helpers import MODEL
    from test_native_scoped_metrics import derived, files, prepare_tables
    from warehouse_build_helpers import _next

    client, gateway, *_ = warehouse
    prepare_tables(warehouse, routes=True)
    docs = derived()
    commit(client, propose(client, files(docs)))
    build_release(client)
    for col in gateway.tables_rows:
        if col["column_name"] in ("paid_cny", "cost_cny"):
            col["column_name"] += "_new"
    _next(warehouse)
    listing = data(client.get(JOBS))
    assert listing["root_cause_count"] == 2
    assert len(listing["impacts"]) > 2
    assert all(group["affected_count"] > 1 for group in listing["root_cause_groups"])
    build_release(client)
    model = docs[MODEL]
    profit = "metric:air__profit"
    for index in (1, -1):
        model["datasets"][0]["fields"][index]["expression"]["sql"] += "_new"
        commit(
            client,
            propose(client, [dict(operation="update", file_path=MODEL, structured_doc=model)]),
        )
        rid = build_release(client)
        listing = data(client.get(JOBS))
        causes = [c for row in listing["impacts"] if row["ref"] == profit for c in row["causes"]]
        assert not any("paid_cny" in c["reason"] for c in causes)
        assert any("cost_cny" in c["reason"] for c in causes) is (index == 1)
        assert listing["root_cause_count"] == (1 if index == 1 else 0)
        assert search(warehouse, rid)["evidence"][profit]["sql_eligible"] is (index == -1)


def test_join_expiry_revocation_and_reviewed_replacement(warehouse, monkeypatch):
    from datetime import datetime, timedelta

    from native_adp_helpers import MODEL, REVIEW
    from test_build_sources import compile_project
    from test_join_proofs import JOIN, report
    from test_native_scoped_metrics import TOTAL, extension, files, prepare_tables, scoped, vendor

    from semantica_agent.modules.semantics import join_proofs

    client = warehouse[0]
    prepare_tables(warehouse)
    docs = scoped()
    model = docs[MODEL]
    for ds in model["datasets"]:
        ds["nonportable_extensions"] = vendor(grain=["order_code"])
    link = dict(
        name="pair",
        from_columns=["order_code"],
        to_columns=["order_code"],
        to="other_orders",
        nonportable_extensions=vendor(ref=JOIN, is_default_join=True),
    )
    link["from"] = "orders"
    model["relationships"] = [link]
    commit(client, propose(client, files(docs)))

    def publish_report():
        digest = report(client)
        extension(link)["quality_report_sha256"] = digest
        prop = propose(client, [dict(operation="update", file_path=MODEL, structured_doc=model)])
        commit(client, prop)
        return prop, digest, build_release(client)

    from test_build_rollback import _rollback_url

    from semantica_agent.modules.builds.delivery import revision_delivery

    def check_isolated_join():
        listing = data(client.get(JOBS))
        (group,) = listing["root_cause_groups"]
        assert group["cause_code"] == "join_proof" and group["root_ref"] == JOIN
        assert {JOIN, TOTAL} <= set(group["affected_refs"])
        with warehouse[2]() as db:
            delivery = revision_delivery(
                db, "proj_dw", None, listing["current"]["c_commit"], affected=[TOTAL],
                settings=client.app.state.settings,
            )
            assert delivery.eligibility == "blocked"
            assert group["summary"] in delivery.blocking_reasons

    isolated = build_release(client)
    check_isolated_join()
    prop, digest, initial = publish_report()
    assert search(warehouse, initial)["evidence"][TOTAL]["sql_eligible"]
    assert not data(client.get(JOBS))["root_cause_groups"]
    rollback = data(
        client.post(_rollback_url(isolated, JOBS), json=dict(expected_release_id=initial))
    )
    assert {JOIN, TOTAL} <= set(rollback["disabled"])
    check_isolated_join()
    data(client.post(_rollback_url(initial, JOBS), json=dict(expected_release_id=isolated)))

    def replay_total(release=initial):
        from types import SimpleNamespace

        from semantica_agent.modules.chat.journal import visible_events
        from semantica_agent.modules.chat.models import RunEvent

        run = SimpleNamespace(project_id="proj_dw", release_id=release)
        citation = dict(zone="C", ref=TOTAL, detail="已审合计", detail_refs=[JOIN])
        event = RunEvent(event="tool.result", data=dict(citations=[citation]))
        with warehouse[2]() as db:
            return visible_events(db, run, [event], settings=client.app.state.settings)[0].data[
                "citations"
            ]

    assert replay_total()[0]["detail"] == "已审合计"

    def reasons():
        impact = next(r for r in data(client.get(JOBS))["impacts"] if r["ref"] == TOTAL)
        return {r["cause_code"] for r in impact["causes"] if not r["recovery_basis"]}

    def assert_build_eligibility(expected):
        candidate = compile_project(client, "proj_dw")
        assert (JOIN in candidate.get("join_proofs", {})) == expected
        assert candidate["evidence"][TOTAL]["sql_eligible"] is expected

    assert_build_eligibility(True)
    report_path = (
        client.app.state.settings.resolved_zone_a_snapshot_root
        / "join_quality"
        / "proj_dw"
        / (digest + ".json")
    )
    saved = report_path.rename(report_path.with_suffix(".saved"))
    try:
        assert_build_eligibility(False)
        assert not replay_total()
        assert reasons() == {"join_proof"}
        assert not search(warehouse, initial)["evidence"][TOTAL]["sql_eligible"]
    finally:
        saved.replace(report_path)
    assert_build_eligibility(True)

    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(days=2)

    with monkeypatch.context() as patch:
        patch.setattr(join_proofs, "datetime", Later)
        assert_build_eligibility(False)
        assert not replay_total()
        assert not search(warehouse, initial)["evidence"][TOTAL]["sql_eligible"]
        assert reasons() == {"join_proof"}
    assert_build_eligibility(True)
    data(
        client.post(
            f"{REVIEW}/items/{prop['proposal_id']}/revoke-join",
            json=dict(revision=1, ref=JOIN, report_sha256=digest, reason="重复键"),
        )
    )
    assert_build_eligibility(False)
    assert not replay_total()
    broken = build_release(client)
    check_isolated_join()
    assert reasons() == {"join_proof"}
    assert not search(warehouse, broken)["evidence"][TOTAL]["sql_eligible"]
    _, _, latest = publish_report()
    assert not replay_total() and not replay_total(broken)
    assert replay_total(latest)[0]["detail"] == "已审合计"
    assert not reasons()
    assert search(warehouse, latest)["evidence"][TOTAL]["sql_eligible"]
    assert not search(warehouse, initial)["evidence"][TOTAL]["sql_eligible"]


@pytest.mark.parametrize("business", ["missing_exception", "business_conflict"])
def test_two_causes_and_derived_recovery(warehouse, business):
    from native_adp_helpers import MODEL, REVIEW
    from test_native_scoped_metrics import TOTAL, derived, files, prepare_tables
    from warehouse_build_helpers import _next

    client, gateway, *_ = warehouse
    prepare_tables(warehouse, routes=True)
    docs = derived()
    proposal = propose(client, files(docs))
    commit(client, proposal)
    v1 = build_release(client)
    profit = "metric:air__profit"

    def decide(prop, release, key=None, code=business):
        return client.post(
            f"{REVIEW}/items/{prop['proposal_id']}/metric-impact",
            json=dict(
                ref=profit,
                release_id=release,
                cause_code=code,
                revision=1,
                evidence_sha256=prop["evidence_sha256"],
                recovery_for=key,
            ),
        )

    chain = {profit, "metric:air__rate", TOTAL}
    recorded = {business}

    def check(release, *unresolved):
        listing = data(client.get(JOBS))
        assert listing["impacts_verified"] and listing["current"]["release_id"] == release
        impacts = {row["ref"]: row for row in listing["impacts"]}
        view = search(warehouse, release)
        assert view["evidence"][GMV]["sql_eligible"]
        for ref in chain:
            causes = impacts[ref]["causes"]
            assert {c["cause_code"] for c in causes} == recorded
            assert {c["id"] for c in causes if c["cause_code"] == business} == {key}
            assert {c["cause_code"] for c in causes if not c["recovery_basis"]} == set(unresolved)
            assert impacts[ref]["status"] == ("quarantine" if unresolved else "recovered")
            assert view["evidence"][ref]["sql_eligible"] is (not unresolved)
        return view

    key = data(decide(proposal, v1))
    assert key == data(decide(proposal, v1))
    assert decide(proposal, v1, key).status_code == 409
    assert {r["ref"] for r in data(client.get(JOBS))["impacts"]} == chain
    from semantica_agent.modules.query.validation import validate

    view = check(v1, business)
    assert validate(view, "SELECT SUM(paid_cny) FROM hive.air_dw.eligible_orders", "Doris", {GMV})[
        0
    ]["valid"]
    assert not validate(
        view,
        "SELECT SUM(paid_cny) - SUM(cost_cny) FROM hive.air_dw.eligible_orders",
        "Doris",
        {profit},
    )[0]["valid"]
    cost = next(c for c in gateway.tables_rows if c["column_name"] == "cost_cny")
    cost["column_name"] = "cost_new"
    _next(warehouse)
    recorded.add("physical")
    check(v1, business, "physical")
    client.app.state.settings.build_strict_isolation = True
    failed = data(client.post(JOBS, json=dict(mode="full", trigger_reason="严格隔离")))
    assert failed["status"] == "failed"
    check(v1, business, "physical")
    client.app.state.settings.build_strict_isolation = False
    broken = build_release(client)
    check(broken, business, "physical")
    model = docs[MODEL]
    ds = model["datasets"][0]
    ds["fields"][-1]["expression"]["sql"] = "cost_new"

    def update():
        change = dict(operation="update", file_path=MODEL, structured_doc=model)
        p = propose(client, [change])
        commit(client, p)
        return p

    update()
    partial = build_release(client)
    sql = "SELECT SUM(paid_cny) - SUM(cost_new) FROM hive.air_dw.eligible_orders"
    recorded.remove("physical")
    assert not validate(check(partial, business), sql, "Doris", {profit})[0]["valid"]
    gateway.tables_rows[0]["table_comment"] = "无关说明"
    _next(warehouse)
    partial = build_release(client)
    check(partial, business)
    ds["metrics"][1]["expression"]["sql"] = "SUM(pay_amount) - SUM(cost) * 2"
    fixed = update()
    wrong = "business_conflict" if business == "missing_exception" else "missing_exception"
    assert decide(fixed, partial, key, wrong).status_code == 409
    assert data(decide(fixed, partial, key)) == key
    from native_adp_helpers import ONTOLOGY

    ontology = docs[ONTOLOGY]
    ontology["ontology"][0]["description"] = "订单标识说明更新"
    commit(
        client,
        propose(client, [dict(operation="update", file_path=ONTOLOGY, structured_doc=ontology)]),
    )
    assert data(decide(fixed, partial, key)) == key
    check(partial, business)
    v2 = build_release(client)
    corrected = sql.replace("SUM(cost_new)", "SUM(cost_new) * 2")
    assert validate(check(v2), corrected, "Doris", {profit})[0]["valid"]
    for earlier in (v1, broken, partial):
        pinned = search(warehouse, earlier)
        assert all(not pinned["evidence"][ref]["sql_eligible"] for ref in chain)
    path = JOBS.removesuffix("/jobs") + "/snapshots/" + v1 + "/rollback"
    data(client.post(path, json=dict(expected_release_id=v2)))
    recorded.add("physical")
    check(v1, business, "physical")


def test_description_edit_without_recovery_keeps_business_disable(warehouse):
    from native_adp_helpers import MODEL, REVIEW
    from test_native_scoped_metrics import derived, files, prepare_tables

    client = warehouse[0]
    prepare_tables(warehouse)
    docs = derived()
    base = propose(client, files(docs))
    commit(client, base)
    v1 = build_release(client)

    key = data(
        client.post(
            REVIEW + "/items/" + base["proposal_id"] + "/metric-impact",
            json=dict(
                release_id=v1,
                ref=GMV,
                revision=1,
                evidence_sha256=base["evidence_sha256"],
                cause_code="business_conflict",
            ),
        )
    )
    assert key and not search(warehouse, v1)["evidence"][GMV]["sql_eligible"]

    # Editing only metric description without a reviewed recovery_for must NOT clear the disable.
    model = docs[MODEL]
    model["datasets"][0]["metrics"][0]["description"] = "仅调整展示文案说明"
    cosmetic = propose(client, [dict(operation="update", file_path=MODEL, structured_doc=model)])
    commit(client, cosmetic)
    v2 = build_release(client)
    assert not search(warehouse, v2)["evidence"][GMV]["sql_eligible"]
    items = {i["ref"]: i for i in data(client.get(JOBS))["impacts"]}
    assert items[GMV]["status"] == "quarantine"
    assert any(c["id"] == key and not c["recovery_basis"] for c in items[GMV]["causes"])
