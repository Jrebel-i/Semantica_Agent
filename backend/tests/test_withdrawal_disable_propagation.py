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
    assert data(client.get(rollback))["target"]["release_id"] == rid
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
    assert REF in search(warehouse, rid)["topics"]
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
    assert REF in search(warehouse, rid)["topics"]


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

    from semantica_agent.modules.builds.policy import baseline
    from semantica_agent.modules.builds.visibility import source_failures
    from semantica_agent.modules.chat.router import _source_snapshot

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

    with _source_snapshot(engine) as db:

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
def test_snapshot_damage_hides_topic_until_restore(warehouse, sources, corrupt, reader):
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
            assert data(client.get(JOBS))["current"]["release_id"] == rid
        assert REF not in search(warehouse, rid)["topics"]
    finally:
        original.replace(path)
    assert REF in search(warehouse, rid)["topics"]


@pytest.mark.parametrize("reader", ("history", "replay", "stop", "preview", "confirm", "unrelated"))
@pytest.mark.parametrize("corrupt", (b"", b"{}"))
def test_chat_filters_damaged_topic_until_restore(warehouse, sources, reader, corrupt):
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
    chat = data(client.get(path))
    assert not chat["shares"]
    assert GMV in refs(chat["runs"][-1]["events"])
    assert any(REF in refs(run["events"]) for run in chat["runs"])


def test_unverified_current_manifest_is_rejected(warehouse):
    from semantica_agent.core.errors import AppError

    client = warehouse[0]
    prepare(warehouse)
    commit(client, propose(client, native_files()))
    rid = build_release(client)
    for manifest in ("{}", '{"chunks":[]}', '{"evidence_manifest":[]}'):
        with warehouse[2].begin() as db:
            db.scalar(select(Build).filter_by(release_id=rid)).manifest = manifest
        with pytest.raises(AppError) as error:
            search(warehouse, rid)
        assert error.value.code == "RELEASE_INVALID"


def test_dependency_and_replacement_cycles():
    from semantica_agent.modules.builds.graph_utils import manifest_dependencies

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
        assert manifest_dependencies(view)[1] == {left, right, child}


def test_reviewed_refund_filter_is_enforced_on_new_release(warehouse):
    from native_adp_helpers import MODEL
    from test_native_scoped_metrics import documents, extension, files

    from semantica_agent.modules.query.validation import validate

    client = warehouse[0]
    prepare(warehouse)
    docs = documents()
    initial = propose(client, files(docs))
    commit(client, initial)
    old = build_release(client)

    model = docs[MODEL]
    metric = model["datasets"][0]["metrics"][0]
    extension(metric)["required_filters"] = ["pay_amount > 0"]
    metric["description"] = "排除退款和零支付订单。"
    fixed = propose(client, [dict(file_path=MODEL, operation="update", structured_doc=model)])
    commit(client, fixed)
    latest = build_release(client)
    view = search(warehouse, latest)
    sql = "SELECT SUM(paid_cny) FROM hive.air_dw.eligible_orders"
    assert not validate(view, sql, "Doris", {GMV}, allow_manifest_fallback=True)[0]["valid"]
    assert validate(
        view, sql + " WHERE paid_cny > 0", "Doris", {GMV}, allow_manifest_fallback=True
    )[0]["valid"]
    assert validate(
        search(warehouse, old), sql, "Doris", {GMV}, allow_manifest_fallback=True
    )[0]["valid"]


def test_new_formula_does_not_change_older_release(warehouse):
    from native_adp_helpers import MODEL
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
    for rid in (latest, old):
        view = search(warehouse, rid)
        for ref in (profit, TOTAL):
            assert view["evidence"][ref]["sql_eligible"]
    assert (
        search(warehouse, latest)["evidence"][profit] != search(warehouse, old)["evidence"][profit]
    )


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
    from semantica_agent.modules.query.live_schema import (
        check_physical_drift,
        referenced_tables_for_refs,
        resolve_live_schema,
    )

    profit = "metric:air__profit"

    def missing(rid):
        view = search(warehouse, rid)
        assert view["evidence"][profit]["sql_eligible"]
        with warehouse[2]() as db:
            schema = resolve_live_schema(
                db, client.app.state.settings, "proj_dw", referenced_tables_for_refs(view, {profit})
            )
        return {f["column"] for f in check_physical_drift(view, {profit}, schema)}

    assert missing(build_release(client)) == {"paid_cny", "cost_cny"}
    model = docs[MODEL]
    for index in (1, -1):
        model["datasets"][0]["fields"][index]["expression"]["sql"] += "_new"
        commit(
            client,
            propose(client, [dict(operation="update", file_path=MODEL, structured_doc=model)]),
        )
        rid = build_release(client)
        assert missing(rid) == ({"cost_cny"} if index == 1 else set())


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

    isolated = build_release(client)
    assert search(warehouse, isolated)["evidence"][TOTAL]["sql_eligible"]
    prop, digest, initial = publish_report()
    assert search(warehouse, initial)["evidence"][TOTAL]["sql_eligible"]
    data(client.post(_rollback_url(isolated, JOBS), json=dict(expected_release_id=initial)))
    assert search(warehouse, isolated)["evidence"][TOTAL]["sql_eligible"]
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

    def assert_build_eligibility():
        candidate = compile_project(client, "proj_dw")
        assert candidate["evidence"][TOTAL]["sql_eligible"]
        assert replay_total()[0]["detail"] == "已审合计"
        assert search(warehouse, initial)["evidence"][TOTAL]["sql_eligible"]

    report_path = (
        client.app.state.settings.resolved_zone_a_snapshot_root
        / "join_quality"
        / "proj_dw"
        / (digest + ".json")
    )
    saved = report_path.rename(report_path.with_suffix(".saved"))
    try:
        assert_build_eligibility()
    finally:
        saved.replace(report_path)
    assert_build_eligibility()

    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(days=2)

    with monkeypatch.context() as patch:
        patch.setattr(join_proofs, "datetime", Later)
        assert_build_eligibility()
    data(
        client.post(
            f"{REVIEW}/items/{prop['proposal_id']}/revoke-join",
            json=dict(revision=1, ref=JOIN, report_sha256=digest, reason="重复键"),
        )
    )
    assert_build_eligibility()
    # Proof-only revocation does not change the source digest or schedule new work.
    result = data(client.post(JOBS, json={"mode": "full", "trigger_reason": "撤销后复核"}))
    revoked = result["release_id"]
    assert revoked == initial
    assert search(warehouse, revoked)["evidence"][TOTAL]["sql_eligible"]
    _, _, latest = publish_report()
    for release in (initial, revoked, latest):
        assert replay_total(release)[0]["detail"] == "已审合计"
        assert search(warehouse, release)["evidence"][TOTAL]["sql_eligible"]
