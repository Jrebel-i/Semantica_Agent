"""Authoritative JOIN proof checks over the project review and publication APIs."""

import hashlib
import json
from datetime import UTC, datetime, timedelta

import yaml
from test_build_sources import prepare_warehouse
from test_zone_b_publication import warehouse as warehouse
from test_zone_c_git_commit import _air_docs

PID = "proj_dw"
ZONE = "/api/v1/knowledge/proj_dw/zone-c"
QUEUE = "/api/v1/distillation/proj_dw"
JOIN = "join:air__ticket_terminal"
PATH = "semantic_models/air.semantic_model.yaml"
HEALTHY = "metric:air__net_sales_amt"
METRIC = "metric:air__ticket_count"


def ledger(client):
    result = client.get(ZONE + "/mapping-ledger")
    assert result.is_success, result.text
    return {a["ref"]: a for a in result.json()["data"]["items"]}


def test_proof_scope_binds_both_physical_tables_and_ordered_keys(warehouse):
    client = warehouse[0]
    batch = prepare_warehouse(warehouse)
    join = ledger(client)[JOIN]
    assert not join["sql_eligible"]
    scope = join.get("join_scope")
    assert scope and scope["batch_id"] == batch["batch_id"] and scope["project_id"] == PID
    assert scope["tables"] == [
        "hive.air_dw.dwd_air_order_issue_di",
        "hive.air_dw.dim_client_terminal",
    ]
    assert scope["keys"] == [["terminal_id", "terminal_id"]]
    assert scope["alignment"] == ["day_num", "day_num"]
    assert scope["source_sha256"] == batch["manifest_sha256"]
    assert len(scope["mapping_sha256"]) == 64


def report(client, **changes):
    scope = ledger(client)[JOIN]["join_scope"]
    now = datetime.now(UTC)
    payload = dict(
        scope=scope,
        kind="full_snapshot",
        verified_by="quality-team",
        verified_at=(now - timedelta(seconds=1)).isoformat(),
        expires_at=(now + timedelta(days=1)).isoformat(),
        right=dict(rows=2, distinct_keys=2, null_keys=0, overlapping_intervals=0),
    )
    payload.update(changes)
    root = client.app.state.settings.resolved_zone_a_snapshot_root / "join_quality" / PID
    root.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(payload).encode()
    digest = hashlib.sha256(raw).hexdigest()
    (root / (digest + ".json")).write_bytes(raw)
    (root / "air__ticket_terminal.active").write_text(digest)
    return digest


def propose(client, digest, *, metric=False, alter=None):
    docs = _air_docs()
    mapping = yaml.safe_load(docs[PATH])
    join = mapping["relationships"][0]
    join["nonportable_extensions"][0]["data"]["quality_report_sha256"] = digest
    if alter:
        join.update(alter)
    files = [dict(file_path=PATH, operation="update", structured_doc=mapping)]
    if metric:
        mapping["datasets"][1]["metrics"] = [
            dict(
                name="issued_count",
                display_name="按终端统计出票",
                description="按客票行计数",
                expression={"sql": "COUNT(ticket_no)"},
                nonportable_extensions=[
                    dict(
                        vendor_name="SEMANTICA",
                        data=dict(
                            schema_version=1,
                            ref=METRIC,
                            required_filters=["day_num = 1"],
                            supported_dimensions=["concept:channel__android_native_client"],
                        ),
                    )
                ],
            )
        ]
    r = client.post(QUEUE + "/proposals", json=dict(source="manual", title="关联审批", files=files))
    assert r.is_success, r.text
    return r.json()["data"]


def approve(client, item):
    return client.post(
        QUEUE + "/items/" + item["proposal_id"] + "/decide",
        json=dict(
            action="approve",
            expected_revision=1,
            expected_manifest_sha256=item["manifest_sha256"],
            expected_evidence_sha256=item["evidence_sha256"],
        ),
    )


def commit(client, item):
    return client.post(ZONE + "/commits", json=dict(proposal_id=item["proposal_id"], revision=1))


def test_s11_only_approves_current_authorized_full_unique_reports(warehouse):
    client = warehouse[0]
    prepare_warehouse(warehouse)
    right = dict(rows=2, distinct_keys=2, null_keys=0, overlapping_intervals=0)
    for changes in [
        dict(kind="sample"),
        dict(kind="lineage"),
        dict(right=right | dict(distinct_keys=1)),
        dict(right=right | dict(overlapping_intervals=1)),
        dict(right=right | dict(null_keys=1)),
        dict(expires_at="2020-01-01T00:00:00+00:00"),
        dict(scope=ledger(client)[JOIN]["join_scope"] | dict(project_id="another")),
        dict(scope=ledger(client)[JOIN]["join_scope"] | dict(keys=[])),
    ]:
        item = propose(client, report(client, **changes))
        result = approve(client, item)
        assert result.status_code == 409 and result.json()["code"] == "JOIN_REPORT_INVALID", (
            result.text
        )
    valid = report(client)
    assert approve(client, propose(client, "1" * 64)).status_code == 409
    item = propose(client, valid)
    assert item.get("join_reports", {}).get(JOIN, {}).get("verified_by") == "quality-team"
    granted = approve(client, item)
    assert granted.is_success, granted.text
    report(client, kind="sample")
    assert commit(client, item).status_code == 409


def approved(client, **options):
    digest = report(client, **options)
    item = propose(client, digest, metric=True)
    result = approve(client, item)
    assert result.is_success, result.text
    result = commit(client, item)
    assert result.is_success, result.text
    return digest, item


def test_approved_join_only_inherits_the_verified_terminal_binding(warehouse):
    from test_build_sources import compile_project

    client = warehouse[0]
    prepare_warehouse(warehouse)
    digest, item = approved(client)
    data = ledger(client)
    assert data[JOIN]["sql_eligible"], data[JOIN]["issues"]
    proof = data[JOIN]["join_proof"]
    assert proof["report_sha256"] == digest and proof["proposal_id"] == item["proposal_id"]
    assert proof["revision"] == 1 and proof["reviewer_user_id"]
    assert data[METRIC]["sql_eligible"]
    assert {JOIN, "binding:air__terminal_android"} <= set(data[METRIC]["sources"])
    assert "binding:air__sales_android" not in data[METRIC]["sources"]
    view = compile_project(client, PID)
    assert JOIN not in view.get("join_proofs", {})
    assert view["evidence"][METRIC]["sql_eligible"]
    assert view["evidence"][HEALTHY]["sql_eligible"]
    report(client, kind="sample")
    bad = compile_project(client, PID)
    assert not {JOIN, METRIC}.intersection(bad["quarantine"])
    assert all(bad["evidence"][ref]["sql_eligible"] for ref in (JOIN, METRIC))
    assert bad["evidence"][HEALTHY]["sql_eligible"]


def release(warehouse, mode="full"):
    from test_build_incremental import execute, submit

    from semantica_agent.modules.builds.views import read_release
    from semantica_agent.modules.jobs.models import BackgroundJob

    client, _, factory, _ = warehouse
    job = submit(client, mode, "/api/v1/builds/proj_dw/jobs")
    execute(client, job)
    with factory() as session:
        uid = session.get(BackgroundJob, job).user_id
    state = client.app.state
    return lambda: read_release(state.engine, state.settings, PID, user_id=uid)


def test_refresh_and_rollback_never_revive_the_proof(warehouse):
    from warehouse_build_helpers import _next

    client = warehouse[0]
    prepare_warehouse(warehouse)
    approved(client)
    read = release(warehouse)
    original = read()
    assert original.manifest["evidence"][METRIC]["sql_eligible"]
    _next(warehouse)
    assert read().manifest["evidence"][METRIC]["sql_eligible"]
    release(warehouse, "incremental")
    path = f"/api/v1/builds/proj_dw/snapshots/{original.release_id}/rollback"
    result = client.get(path)
    assert result.is_success, result.text
    assert result.json()["data"]["target"]["release_id"] == original.release_id
    rollback = client.post(path, json=dict(expected_release_id=read().release_id))
    assert rollback.is_success, rollback.text
    restored = read()
    assert restored.release_id == original.release_id
    assert JOIN not in restored.manifest.get("join_proofs", {})
    assert restored.manifest["evidence"][METRIC]["sql_eligible"]
    assert restored.manifest["evidence"][HEALTHY]["sql_eligible"]


def test_revocation_is_terminal_and_scoped_without_new_build(warehouse):
    client = warehouse[0]
    prepare_warehouse(warehouse)
    digest, item = approved(client)
    read = release(warehouse)
    old = read()
    path = QUEUE + "/items/" + item["proposal_id"] + "/revoke-join"
    body = dict(revision=1, ref=JOIN, report_sha256=digest, reason="质量复查发现重复键")
    assert client.post(path, json=body | dict(report_sha256="f" * 64)).status_code == 409
    assert read().manifest["evidence"][METRIC]["sql_eligible"]
    revoked = client.post(path, json=body)
    assert revoked.is_success, revoked.text
    current = read()
    assert current.release_id == old.release_id
    assert current.manifest["evidence"][JOIN]["sql_eligible"]
    assert current.manifest["evidence"][METRIC]["sql_eligible"]
    assert current.manifest["evidence"][HEALTHY]["sql_eligible"]
    assert JOIN not in current.manifest.get("join_proofs", {})
    assert "撤销" in str(ledger(client)[JOIN]["issues"])
    assert approve(client, propose(client, digest)).status_code == 409


def test_aggregate_reference_and_duplicate_temporal_coverage(warehouse):
    """Independent QA fixture. The application never obtains these source rows."""
    from sqlalchemy import create_engine, text

    client = warehouse[0]
    prepare_warehouse(warehouse)
    db = create_engine("sqlite://")
    try:
        with db.begin() as conn:
            conn.execute(text("CREATE TABLE tickets(id INT, day INT, amount INT)"))
            conn.execute(text("CREATE TABLE terminals(id INT, day INT, start INT, finish INT)"))
            conn.execute(text("INSERT INTO tickets VALUES(1,1,120),(1,1,80),(1,2,35)"))
            conn.execute(text("INSERT INTO terminals VALUES(1,1,1,2),(1,2,2,3)"))
            total = text("""SELECT sum(amount) FROM tickets t JOIN terminals d
                          ON t.id=d.id AND t.day=d.day""")

            def counts():
                return dict(
                    rows=conn.scalar(text("SELECT count(*) FROM terminals")),
                    distinct_keys=conn.scalar(
                        text("SELECT count(*) FROM (SELECT DISTINCT id,day FROM terminals)")
                    ),
                    null_keys=0,
                    overlapping_intervals=conn.scalar(
                        text("""
                   SELECT count(*) FROM terminals a JOIN terminals b ON a.rowid<b.rowid
                   AND a.id=b.id AND a.start<b.finish AND b.start<a.finish""")
                    ),
                )

            approved(client, right=counts())
            read = release(warehouse)
            assert read().manifest["evidence"][METRIC]["sql_eligible"]
            assert conn.scalar(total) == 235
            conn.execute(text("INSERT INTO terminals VALUES(1,1,1,3)"))
            assert conn.scalar(total) == 435
            bad = counts()
            assert bad["overlapping_intervals"] == 2 and bad["rows"] > bad["distinct_keys"]
            digest = report(client, right=bad)
            assert read().manifest["evidence"][METRIC]["sql_eligible"]
            assert read().manifest["evidence"][HEALTHY]["sql_eligible"]
            assert approve(client, propose(client, digest)).status_code == 409
    finally:
        db.dispose()


def test_one_to_one_requires_both_sides_and_all_keys(warehouse):
    client = warehouse[0]
    prepare_warehouse(warehouse, ticket_grain=["day_num", "terminal_id"])
    mapping = yaml.safe_load(_air_docs()[PATH])
    join = mapping["relationships"][0]
    join["cardinality"] = "OneToOne"
    tickets = next(row for row in mapping["datasets"] if row["name"] == "tickets")
    tickets["nonportable_extensions"][0]["data"]["grain"] = ["day_num", "terminal_id"]

    def submit():
        result = client.post(
            QUEUE + "/proposals",
            json=dict(
                title="双向核验",
                files=[dict(file_path=PATH, operation="update", structured_doc=mapping)],
            ),
        )
        assert result.is_success, result.text
        return result.json()["data"]

    item = submit()
    assert approve(client, item).is_success
    assert commit(client, item).is_success
    join["nonportable_extensions"][0]["data"]["quality_report_sha256"] = report(client)
    rejected = approve(client, submit())
    assert rejected.status_code == 409 and "左侧" in rejected.text, rejected.text
    left = dict(rows=3, distinct_keys=2, null_keys=0, overlapping_intervals=0)
    join["nonportable_extensions"][0]["data"]["quality_report_sha256"] = report(client, left=left)
    assert approve(client, submit()).status_code == 409
    join["nonportable_extensions"][0]["data"]["quality_report_sha256"] = report(
        client, left=left | dict(distinct_keys=3)
    )
    item = submit()
    assert approve(client, item).is_success
    assert commit(client, item).is_success
    assert ledger(client)[JOIN]["sql_eligible"]


def test_revoke_rechecks_actor_after_waiting_for_project_lock(warehouse):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from sqlalchemy import event, select

    from semantica_agent.modules.distillation.models import DistillationDecision
    from semantica_agent.modules.iam.models import AuthAuditLog, IamRole, IamUser
    from semantica_agent.modules.projects.models import Project
    from semantica_agent.modules.warehouse.publication import lock_project

    client, _, factory, _ = warehouse
    prepare_warehouse(warehouse)
    digest, item = approved(client)
    path = QUEUE + "/items/" + item["proposal_id"] + "/revoke-join"
    body = dict(revision=1, ref=JOIN, report_sha256=digest, reason="核验权限")
    engine = client.app.state.engine
    waiting = Event()

    def started(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("UPDATE") and "b_table_count" in statement:
            waiting.set()

    with ThreadPoolExecutor(max_workers=1) as pool, factory() as writer:
        user = writer.scalar(select(IamUser).where(IamUser.username == "publisher"))
        role = writer.get(IamRole, user.role_id)
        project = writer.get(Project, PID)
        decisions = select(DistillationDecision).where(DistillationDecision.action == "revoke_join")
        audits = select(AuthAuditLog).where(AuthAuditLog.action == "join_proof_revoked")
        for record, field, value, status in (
            (role, "enabled", False, 403),
            (role, "permissions_json", "[]", 403),
            (user, "status", "pending", 403),
            (user, "status", "disabled", 401),
            (project, "status", "archived", 409),
        ):
            previous = getattr(record, field)
            waiting.clear()
            lock_project(writer, PID)
            event.listen(engine, "before_cursor_execute", started)
            try:
                request = pool.submit(client.post, path, json=body)
                assert waiting.wait(10)
                setattr(record, field, value)
                writer.commit()
                assert request.result(timeout=10).status_code == status
            finally:
                event.remove(engine, "before_cursor_execute", started)
            assert not writer.scalar(decisions) and not writer.scalar(audits)
            if record is project:
                assert client.post(path, json=body).status_code == 409
            setattr(record, field, previous)
            writer.commit()
        assert client.post(path, json=body).is_success
        assert writer.scalars(decisions).one().evidence_sha256 == digest
        assert writer.scalars(audits).one().outcome == "success"
