"""S05.4 — publication gates using the real API and an isolated metadata source."""

import json
import secrets
from dataclasses import replace
from datetime import UTC, datetime
from itertools import product

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from test_dtb_pull import TEST_KEK, FakeDtbGatewayClient

from semantica_agent.app import create_app
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.iam.usecases import bootstrap_admin_user
from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.warehouse.gateway import DtbGatewayError
from semantica_agent.modules.warehouse.models import (
    DtbPullBatch,
    ZoneBLineageEdge,
    ZoneBTableSnapshot,
)
from semantica_agent.modules.warehouse.usecases import migration_columns, migration_lineage

BASE = "/api/v1/builds/proj_dw/dtb-pull"
CONFIG = {"catalog_whitelist": ["hive"], "enabled": True}
CATALOG = "/api/v1/knowledge/proj_dw/zone-b/catalog-tree"


@pytest.fixture
def warehouse(migrated_settings_factory, tmp_path):
    # Shared build tests explicitly exercise the interval before manual import.
    yield from _warehouse(migrated_settings_factory, tmp_path, auto_deliver_and_publish=False)


@pytest.fixture
def auto_warehouse(migrated_settings_factory, tmp_path):
    yield from _warehouse(migrated_settings_factory, tmp_path)


def _warehouse(migrated_settings_factory, tmp_path, *, configure=True, **options):
    base, _ = migrated_settings_factory()
    settings = base.model_copy(
        update={
            "zone_a_snapshot_root": tmp_path / "snapshots",
            "credential_master_keys": TEST_KEK,
            "dtb_pull_max_sync_polls": 1,
        }
    )
    gateway = FakeDtbGatewayClient()
    app = create_app(settings)
    app.state.dtb_gateway_client = gateway
    with TestClient(app) as client:
        password = secrets.token_urlsafe(24) + "Aa2!"
        bootstrap_admin_user(
            app.state.engine, username="publisher", password=password, display_name="Publisher"
        )
        login = client.post(
            "/api/v1/auth/admin/login", json={"username": "publisher", "password": password}
        )
        client.headers.update({"Authorization": "Bearer " + login.json()["data"]["access_token"]})
        assert (
            client.post(
                "/api/v1/projects",
                json={
                    "id": "proj_dw",
                    "name": "Warehouse",
                    "type": "warehouse",
                    "default_dialect": "Doris",
                    "initial_members": [],
                },
            ).status_code
            == 201
        )
        assert (
            client.put(
                "/api/v1/projects/proj_dw/credentials/dtb-pull-key",
                json={"pull_key": secrets.token_urlsafe(30)},
            ).status_code
            == 200
        )
        if configure:
            assert client.put(BASE + "/config", json={**CONFIG, **options}).status_code == 200
        yield (
            client,
            gateway,
            create_session_factory(app.state.engine),
            settings.resolved_zone_a_snapshot_root / "zone_b",
        )


def trigger(client, base=BASE):
    res = client.post(base + "/trigger")
    assert res.status_code == 201, res.text
    return res.json()["data"]


def pull(client, base=BASE):
    from warehouse_gateway_helpers import sync_delivery

    return sync_delivery(client, trigger(client, base), base)


def test_static_change_detection_and_deletion_pause(auto_warehouse):
    client, gw, factory, _ = auto_warehouse
    gw.tables_rows[0].update(grain=["b", "a"], row_count=123)
    first = pull(client)
    assert first["manifest_sha256"] and first["changed_table_count"] == 2
    gw.tables_rows[0]["row_count"] = 987
    assert pull(client)["changed_tables"] == []
    gw.tables_rows[0]["grain"] = ["a", "b"]
    changed = pull(client)
    assert changed["changed_tables"] == ["hive.air_dw.dws_air_ticket_sales_1d"]
    with factory() as s:
        manifest = json.loads(s.get(DtbPullBatch, changed["batch_id"]).manifest_json)
        assert manifest["version"] == "zone-b-v1"
        assert {
            "schema_core_hash",
            "schema_meta_hash",
            "raw_static_hash",
            "lineage_hash",
            "etl_ast_hash",
        } <= manifest["tables"][0].keys()
        assert "row_count" not in str(manifest["tables"])
    gw.tables_rows.pop()
    rejected = pull(client)
    assert rejected["error_code"] == "CIRCUIT_BREAKER_TRIGGERED"
    assert not rejected["deletion_inference_allowed"] and rejected["manifest_sha256"]
    assert client.get(BASE).json()["data"]["config"]["current_batch_id"] == changed["batch_id"]
    relaxed = dict(CONFIG, max_deletions=1, max_table_drop_ratio=0.5, max_column_drop_ratio=0.5)
    assert client.put(BASE + "/config", json=relaxed).is_success
    assert pull(client)["deletion_candidates"] == ["hive.hotel_dw.dwd_hotel_order_di"]


def test_scope_reapproval_and_no_old_batch_access(warehouse):
    client, gw, _, _ = warehouse
    old = pull(client)
    narrower = {**CONFIG, "catalog_whitelist": ["hive.air_dw"]}
    denied = client.put(BASE + "/config", json=narrower)
    assert denied.status_code == 409 and denied.json()["code"] == "SCOPE_CONFIRMATION_REQUIRED"
    assert (
        client.put(BASE + "/config", json={**narrower, "confirm_scope_change": True}).status_code
        == 200
    )
    assert client.get(CATALOG, params={"batch_id": old["batch_id"]}).status_code == 404
    gw.tables_rows.pop()
    fresh = pull(client)
    assert fresh["scope_changed"] and not fresh["deletion_candidates"]
    assert fresh["changed_table_count"] == 1


def test_concurrent_trigger_reuses_pending_query(warehouse):
    client, gw, _, _ = warehouse
    gw.mode = "poll_pending"
    first = pull(client)
    assert first["status"] == "polling"
    assert pull(client)["batch_id"] == first["batch_id"]
    assert len(gw.submit_calls) == 1


def test_history_pages_preserve_scope_and_global_status_without_loading_raw_exports(auto_warehouse):
    from sqlalchemy import event

    client, gateway, factory, _ = auto_warehouse
    snapshots = [pull(client) for _ in range(3)]
    gateway.mode = "poll_pending"
    pending = pull(client)
    with factory.begin() as session:
        # Force tied timestamps, then exclude one batch through scope isolation.
        session.get(DtbPullBatch, snapshots[0]["batch_id"]).scope_hash = "prior"
        for row in session.scalars(select(DtbPullBatch)):
            row.created_at = datetime(2026, 1, 1, tzinfo=UTC)
    succeeded = [s["batch_id"] for s in snapshots[1:]]
    ordered = sorted([pending["batch_id"], *succeeded], reverse=True)
    statements = []

    def capture(conn, cursor, statement, params, context, many):
        if "dtb_pull_batches" in statement or "zone_b_table_snapshots" in statement:
            statements.append(statement)

    event.listen(client.app.state.engine, "before_cursor_execute", capture)
    try:
        assert pull(client) == pending
        for batch in [*snapshots[1:], pending]:
            path = f"{BASE}/batches/{batch['batch_id']}/resume"
            resumed = client.post(path, json={}).raise_for_status().json()["data"]
            if batch == snapshots[1]:
                assert resumed == {**batch, "build_status": "superseded"}
            else:
                assert resumed == batch
        for page, size in product((1, 2, 3, 4), (1, 2)):
            params = dict(page=page, page_size=size)
            data = client.get(BASE, params=params).raise_for_status().json()["data"]
            assert data["total"] == len(ordered)
            assert data["active_batch_id"] == pending["batch_id"]
            assert data["latest_succeeded_batch_id"] == max(succeeded)
            assert data.get("latest_collection_batch", {}).get("batch_id") == ordered[0]
            expected = ordered[(page - 1) * size : page * size]
            assert [item["batch_id"] for item in data["items"]] == expected
        assert client.get(CATALOG).raise_for_status().json()["data"]["total_tables"] == 2
    finally:
        event.remove(client.app.state.engine, "before_cursor_execute", capture)
    for body in (
        "raw_tables_json",
        "raw_tasks_json",
        "manifest_json",
        "b1_ossie_yaml",
        "b3_etl_sql",
    ):
        assert statements and not any(body in query for query in statements)


def test_table_and_task_poll_resumes_consume_one_submission_per_stage(warehouse):
    client, gateway, _, _ = warehouse
    poll = gateway.poll_query_result
    pending = {}

    def pause(**kwargs):
        stage = kwargs["query_key"].split("_")[1]
        answer = poll(**kwargs)
        if not pending[stage]:
            return answer
        pending[stage] -= 1
        if pending[stage] % 2:
            raise DtbGatewayError(category="poll_transient", code="RETRY", message="稍后重试")
        return replace(answer, completed=False)

    gateway.poll_query_result = pause
    for tables, tasks in ((0, 0), (1, 2), (3, 1), (2, 0)):
        pending.update(tbl=tables, tsk=tasks)
        gateway.submit_calls.clear()
        gateway.download_calls.clear()
        batch = pull(client)
        path = f"{BASE}/batches/{batch['batch_id']}/resume"
        for stage in ["tables"] * tables + ["tasks"] * tasks:
            assert batch["status"] == "polling" and batch["current_stage"] == f"poll_{stage}"
            assert len(gateway.submit_calls) == (1 if stage == "tables" else 2)
            batch = (
                client.post(path, json=dict(reconcile_action="continue_poll"))
                .raise_for_status()
                .json()["data"]
            )
        assert batch["status"] == "succeeded"
        assert [call["template_id"] for call in gateway.submit_calls] == [
            "metadata_tables_v1",
            "metadata_tasks_v1",
        ]
        assert gateway.download_calls == [batch["table_query_key"], batch["task_query_key"]]


@pytest.mark.parametrize("stage", ["tables", "tasks"])
def test_ambiguous_submit_at_either_stage_never_retries_without_reconciliation(warehouse, stage):
    client, gateway, _, _ = warehouse
    submit = gateway.submit_async_query

    def interrupt(**kwargs):
        if kwargs["template_id"] == f"metadata_{stage}_v1":
            gateway.mode = "submit_unknown"
        return submit(**kwargs)

    gateway.submit_async_query = interrupt
    batch = pull(client)
    assert batch["status"] == "needs_reconcile"
    assert batch["failure_stage"] == f"submit_{stage}"
    path = f"{BASE}/batches/{batch['batch_id']}/resume"
    for _ in range(2):
        assert client.post(path, json=dict(reconcile_action="continue_poll")).status_code == 409
        assert client.post(BASE + "/trigger").status_code == 409
    assert len(gateway.submit_calls) == (1 if stage == "tables" else 2)


def test_only_verified_delivery_can_queue_a_candidate(warehouse):
    client, _, factory, root = warehouse
    batch = pull(client)
    path = BASE + "/batches/" + batch["batch_id"] + "/confirm-import"
    from semantica_agent.modules.warehouse.snapshot_store import publish

    with factory() as s:
        assert not s.scalar(select(BackgroundJob).where(BackgroundJob.kind == "s07_build"))
        row = s.get(DtbPullBatch, batch["batch_id"])
        tables = list(
            s.scalars(select(ZoneBTableSnapshot).where(ZoneBTableSnapshot.batch_id == row.batch_id))
        )
        publish(root, json.loads(row.manifest_json), tables)
    manifest = root / batch["manifest_sha256"] / "manifest.json"
    original = manifest.read_bytes()
    manifest.chmod(0o640)
    manifest.write_bytes(b"{}")
    assert client.post(path).json()["code"] == "SNAPSHOT_INVALID"
    assert client.get(BASE).json()["data"]["config"]["current_batch_id"] is None
    manifest.write_bytes(original)
    manifest.chmod(0o440)
    confirmed = client.post(path)
    assert confirmed.status_code == 200, confirmed.text
    item = confirmed.json()["data"]
    assert item["snapshot_status"] == "imported" and item["build_status"] == "pending_dispatch"
    assert client.post(path).json()["data"]["build_job_id"] == item["build_job_id"]
    with factory() as s:
        job = s.scalars(select(BackgroundJob).where(BackgroundJob.kind == "s07_build")).one()
        assert json.loads(job.payload_json)["manifest_sha256"] == batch["manifest_sha256"]


def test_scope_round_trip_requires_new_baseline(warehouse):
    client, gw, _, _ = warehouse
    pull(client)
    for scope in (["hive.air_dw"], ["hive"]):
        assert (
            client.put(
                BASE + "/config",
                json={**CONFIG, "catalog_whitelist": scope, "confirm_scope_change": True},
            ).status_code
            == 200
        )
    gw.tables_rows.pop()
    fresh = pull(client)
    assert fresh["scope_changed"] and fresh["status"] == "succeeded"
    assert not fresh["deletion_inference_allowed"]


@pytest.mark.parametrize("offset,step", list(product((-1, 0, 1), (-1, 1))))
def test_published_scope_round_trip_requires_full_build(warehouse, monkeypatch, offset, step):
    from datetime import timedelta
    from itertools import count
    from uuid import UUID

    from test_join_proofs import release
    from warehouse_build_helpers import _next

    from semantica_agent.modules.warehouse import usecases

    client, gw, factory, _ = warehouse
    clock = datetime.now(UTC)
    ids = count(100, step)
    monkeypatch.setattr(usecases, "_utc_now", lambda now=None: clock)
    monkeypatch.setattr(usecases, "uuid4", lambda: UUID(int=next(ids) << 80, version=4))
    first = _next(warehouse)
    assert release(warehouse)().manifest["b_version"] == first["b_version"]
    for scope in (["hive.air_dw"], ["hive"]):
        assert (
            client.put(
                BASE + "/config",
                json={**CONFIG, "catalog_whitelist": scope, "confirm_scope_change": True},
            ).status_code
            == 200
        )

    def blocked(code):
        reply = client.post(
            "/api/v1/builds/proj_dw/jobs", json=dict(mode="incremental", trigger_reason="范围往返")
        )
        assert reply.status_code == 409 and reply.json()["code"] == code

    gw.tables_rows.pop()
    clock += timedelta(microseconds=offset)
    if offset < 0 or (offset == 0 and step < 0):
        # A reset that cannot become the latest batch must keep the old scope closed.
        assert pull(client)["failure_category"] == "scope_changed"
        blocked("SNAPSHOT_STALE")
        clock += timedelta(seconds=1)
    new = _next(warehouse)
    with factory() as db:
        fresh = db.get(DtbPullBatch, new["b_version"])
        assert fresh.scope_changed and fresh.status == "succeeded"
        assert not fresh.deletion_inference_allowed
    blocked("FULL_BUILD_REQUIRED")
    clock += timedelta(seconds=1)
    repeated = pull(client)
    assert repeated["status"] == "succeeded" and not repeated["deletion_candidates"]


def test_late_worker_cannot_replace_new_owner(warehouse):
    from datetime import UTC, datetime, timedelta

    client, gw, factory, _ = warehouse
    original = gw.poll_query_result

    def takeover(**kwargs):
        with factory.begin() as s:
            batch = s.scalar(select(DtbPullBatch))
            batch.execution_until = datetime.now(UTC) + timedelta(minutes=1)
            batch.execution_id = "new-worker"
        return original(**kwargs)

    gw.poll_query_result = takeover
    res = client.post(BASE + "/trigger")
    assert res.status_code == 409 and res.json()["code"] == "DTB_LEASE_LOST"
    assert len(gw.submit_calls) == 1
    with factory() as s:
        assert s.scalar(select(DtbPullBatch)).status == "polling"


def test_pending_reconfiguration_does_not_leak_old_tables(warehouse):
    client, gw, _, _ = warehouse
    pull(client)
    gw.mode = "poll_pending"
    pending = pull(client)
    assert pending["status"] == "polling"
    assert (
        client.put(
            BASE + "/config",
            json={**CONFIG, "catalog_whitelist": ["hive.air_dw"], "confirm_scope_change": True},
        ).status_code
        == 200
    )
    assert "hotel_dw" not in client.get(BASE).text
    gw.mode = "ok"
    gw.tables_rows.pop()
    assert pull(client)["status"] == "succeeded"


def test_invalid_whitelist_cannot_fall_back_to_hive(warehouse):
    from semantica_agent.modules.warehouse.models import DtbPullConfig

    client, gw, factory, _ = warehouse
    with factory.begin() as session:
        session.get(DtbPullConfig, "proj_dw").catalog_whitelist_json = "not-json"
    assert client.post(BASE + "/trigger").status_code == 409
    assert not gw.submit_calls


def test_gateway_change_requires_approval(warehouse):
    client, gw, _, _ = warehouse
    pull(client)
    client.app.state.settings = client.app.state.settings.model_copy(update={"dtb_gateway_env": 89})
    assert client.get(BASE).json()["data"]["config"]["scope_approval_required"]
    assert client.post(BASE + "/trigger").status_code == 409
    assert client.put(BASE + "/config", json=CONFIG).status_code == 409
    assert (
        client.put(BASE + "/config", json={**CONFIG, "confirm_scope_change": True}).status_code
        == 200
    )
    gw.tables_rows.pop()
    assert pull(client)["scope_changed"]


def test_unreconciled_submit_remains_visible_until_resolved(warehouse):
    client, gw, _, _ = warehouse
    gw.mode = "submit_unknown"
    pending = pull(client)
    assert pending["status"] == "needs_reconcile"
    change = client.put(
        BASE + "/config",
        json={**CONFIG, "catalog_whitelist": ["hive.air_dw"], "confirm_scope_change": True},
    )
    assert change.status_code == 409
    assert client.get(BASE).json()["data"]["active_batch_id"] == pending["batch_id"]


def test_deletions_accumulate_until_release(auto_warehouse):
    client, gw, _, _ = auto_warehouse
    relaxed = dict(CONFIG, max_deletions=1, max_table_drop_ratio=1, max_column_drop_ratio=1)
    assert client.put(BASE + "/config", json=relaxed).is_success
    rows = [*gw.tables_rows, {**gw.tables_rows[0], "table_name": "third"}]
    names = [f"hive.{r['database_name']}.{r['table_name']}" for r in rows]
    # #41. A restored table no longer contributes to the cumulative deletion count.
    for kept in ((0, 1, 2), (0, 1), (0,), (1, 2), (2,), (0, 2), (0, 1, 2)):
        gw.tables_rows = [rows[i] for i in kept]
        result = pull(client)
        missing = sorted(name for i, name in enumerate(names) if i not in kept)
        if len(missing) > 1:
            assert result["failure_category"] == "deletion_limit_exceeded"
        else:
            assert result["status"] == "succeeded" and result["deletion_candidates"] == missing


def test_conflicting_pagination_and_duplicate_columns_never_publish(warehouse):
    client, gw, _, _ = warehouse
    baseline = pull(client)
    poll = gw.poll_query_result
    gw.poll_query_result = lambda **kw: replace(poll(**kw), pages_expected=2, pages_received=[1, 2])
    assert pull(client)["failure_category"] == "incomplete_pagination"
    gw.poll_query_result = poll
    gw.tables_rows.append({**gw.tables_rows[0], "data_type": "changed"})
    assert pull(client)["failure_category"] == "duplicate_column"
    assert client.get(BASE).json()["data"]["latest_succeeded_batch_id"] == baseline["batch_id"]


def test_only_exact_integers_can_attest_a_single_row_or_page(warehouse):
    client, gateway, _, _ = warehouse
    gateway.tables_rows = gateway.tables_rows[:1]
    gateway.tasks_rows = gateway.tasks_rows[:1]
    baseline = pull(client)
    assert baseline["status"] == "succeeded"
    download = gateway.download_query_artifact

    def mutated_download(**kw):
        artifact = download(**kw)
        if not kw["query_key"].startswith(prefix):
            return artifact
        assert len(artifact.rows) == 1
        return replace(artifact, **{key: [value] if key == "pages_received" else value})

    gateway.download_query_artifact = mutated_download
    for prefix, key, value in product(
        ("qk_tbl", "qk_tsk"), ("total_count", "pages_expected", "pages_received"), (True, 1.0)
    ):
        result = pull(client)
        assert result["status"] == "failed", (prefix, key, value)
        assert result["error_code"] == "DTB_INTEGRITY_CHECK_FAILED"
    assert client.get(BASE).json()["data"]["latest_succeeded_batch_id"] == baseline["batch_id"]


def test_single_attachment_requires_every_ordinal_and_both_totals_before_publish(warehouse):
    client, gateway, _, _ = warehouse
    poll = gateway.poll_query_result
    download = gateway.download_query_artifact
    changes = {}

    def unpaged(read, origin, **kwargs):
        prefix, metadata = changes.get(origin, ("", {}))
        updates = metadata if kwargs["query_key"].startswith(prefix) else {}
        return replace(read(**kwargs), pages_received=None, pages_expected=None, **updates)

    gateway.poll_query_result = lambda **kw: unpaged(poll, "poll", **kw)
    gateway.download_query_artifact = lambda **kw: unpaged(download, "attachment", **kw)
    for rows in (gateway.tables_rows, gateway.tasks_rows):
        for i, row in enumerate(rows, 1):
            row.update(dtb_row_no=i, dtb_row_count=len(rows))
    baseline = pull(client)
    assert baseline["status"] == "succeeded"

    def assert_rejected():
        rejected = pull(client)
        assert rejected["status"] == "failed"
        assert rejected["error_code"] == "DTB_INTEGRITY_CHECK_FAILED"
        assert rejected["failure_stage"] == "verify_integrity"
        assert rejected["snapshot_status"] == "rejected" and not rejected["manifest_sha256"]
        current = client.get(BASE).json()["data"]["latest_succeeded_batch_id"]
        assert current == baseline["batch_id"]

    for row in gateway.tables_rows + gateway.tasks_rows:
        for key in ("dtb_row_no", "dtb_row_count"):
            original = row.pop(key)
            assert_rejected()
            row[key] = original + 1
            assert_rejected()
            row[key] = original
    # Exercise task metadata independently, after the tables pass verification.
    for prefix, origin, metadata in product(
        ("", "qk_tsk"),
        ("poll", "attachment"),
        (dict(total_count=3), dict(total_count=None), dict(truncated=True)),
    ):
        changes[origin] = prefix, metadata
        assert_rejected()
        changes.clear()
    restored = pull(client)
    assert restored["status"] == "succeeded" and restored["manifest_sha256"]
    assert client.get(BASE).json()["data"]["latest_succeeded_batch_id"] == restored["batch_id"]


def test_migration_facts_require_unique_scope_current_batch_and_resolved_columns(auto_warehouse):
    client, gateway, factory, _ = auto_warehouse
    settings = client.app.state.settings
    for row in gateway.tables_rows:
        row.update(table_name="sales", column_name="amount")
    old = pull(client)
    current = pull(client)
    pid, batch = "proj_dw", current["batch_id"]
    names = {"sales", "dw.sales", "air_dw.sales", "hive.air_dw.sales", "hive.unknown.sales"}
    valid = {"air_dw.sales", "hive.air_dw.sales"}
    with factory() as db:
        for project, requested in product(
            (pid, "other"), ({"amount"}, {"missing"}, {"amount", "missing"})
        ):
            expected = [
                (t, "amount", batch)
                for t in sorted(valid)
                if project == pid and "amount" in requested
            ]
            assert list(migration_columns(db, settings, project, names, requested)) == expected
        for i, (level, parsed, source, target, warning) in enumerate(
            product(
                ("column", "table"),
                ("parsed", "unknown"),
                ("resolved", "unresolved"),
                ("resolved", "unresolved"),
                (None, "待核对"),
            )
        ):
            db.add(
                ZoneBLineageEdge(
                    project_id=pid,
                    batch_id=batch,
                    edge_id=f"edge{i}",
                    edge_level=level,
                    evidence_source="sql",
                    parse_status=parsed,
                    source_table_fqn="hive.hotel_dw.sales",
                    source_raw_ref="hotel_dw.sales",
                    source_column=f"value{i}",
                    source_resolution_status=source,
                    target_table_fqn="hive.air_dw.sales",
                    target_raw_ref="air_dw.sales",
                    target_column="amount",
                    target_resolution_status=target,
                    resolution_warning=warning,
                    created_at=datetime.now(UTC),
                )
            )
        db.flush()
        for project, snapshot, table in product((pid, "other"), (batch, old["batch_id"]), valid):
            fact = dict(
                reason="column_exists", table=table, column="amount", batch=snapshot, line=8
            )
            expected = [
                dict(line=8, target="hive.air_dw.sales.amount", source="hive.hotel_dw.sales.value0")
            ]
            if project != pid or snapshot != batch:
                expected = []
            assert migration_lineage(db, settings, project, [fact]) == expected
            assert migration_lineage(db, settings, project, [fact, dict(fact, batch="stale")]) == []


def test_composite_key_and_column_order_are_not_sorted_away():
    from semantica_agent.modules.warehouse.parser import parse_zone_b_tables

    def fingerprint(key, order):
        rows = [
            dict(
                catalog_name="hive",
                database_name="dw",
                table_name="t",
                column_name=col,
                primary_key=key,
                seq_no=idx,
            )
            for idx, col in enumerate(order, 1)
        ]
        return parse_zone_b_tables(raw_rows=rows, whitelist=["hive"])[0].schema_core_hash

    initial = fingerprint(["b", "a"], ["a", "b"])
    assert initial != fingerprint(["a", "b"], ["a", "b"])
    assert initial != fingerprint(["b", "a"], ["b", "a"])
