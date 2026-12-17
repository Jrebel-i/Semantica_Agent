"""S05.4 — publication gates using the real API and an isolated metadata source."""

import json
import secrets

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from test_dtb_pull import TEST_KEK, FakeDtbGatewayClient

from semantica_agent.app import create_app
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.iam.usecases import bootstrap_admin_user
from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.warehouse.models import DtbPullBatch, ZoneBTableSnapshot

BASE = "/api/v1/builds/proj_dw/dtb-pull"
CONFIG = {"catalog_whitelist": ["hive"], "enabled": True}
CATALOG = "/api/v1/knowledge/proj_dw/zone-b/catalog-tree"


@pytest.fixture
def warehouse(migrated_settings_factory, tmp_path):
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
        assert client.put(BASE + "/config", json=CONFIG).status_code == 200
        yield (
            client,
            gateway,
            create_session_factory(app.state.engine),
            settings.resolved_zone_a_snapshot_root / "zone_b",
        )


def pull(client, base=BASE):
    res = client.post(base + "/trigger")
    assert res.status_code == 201, res.text
    return res.json()["data"]


def test_static_change_detection_and_deletion_pause(warehouse):
    client, gw, factory, _ = warehouse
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
    assert rejected["failure_category"] == "deletion_limit_exceeded"
    assert not rejected["deletion_inference_allowed"] and not rejected["manifest_sha256"]
    assert client.get(BASE).json()["data"]["latest_succeeded_batch_id"] == changed["batch_id"]
    assert client.put(BASE + "/config", json={**CONFIG, "max_deletions": 1}).status_code == 200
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


def test_only_verified_delivery_can_queue_a_candidate(warehouse):
    client, _, factory, root = warehouse
    batch = pull(client)
    path = BASE + "/batches/" + batch["batch_id"] + "/confirm-import"
    assert client.post(path).status_code == 409
    from semantica_agent.modules.warehouse.snapshot_store import publish

    with factory() as s:
        assert not s.scalar(select(BackgroundJob).where(BackgroundJob.kind == "s07_build"))
        row = s.get(DtbPullBatch, batch["batch_id"])
        tables = list(
            s.scalars(select(ZoneBTableSnapshot).where(ZoneBTableSnapshot.batch_id == row.batch_id))
        )
        publish(root, json.loads(row.manifest_json), tables)
    confirmed = client.post(path)
    assert confirmed.status_code == 200, confirmed.text
    item = confirmed.json()["data"]
    assert item["snapshot_status"] == "imported" and item["build_status"] == "queued"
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


def test_deletions_accumulate_until_release(warehouse):
    client, gw, _, _ = warehouse
    assert client.put(BASE + "/config", json={**CONFIG, "max_deletions": 1}).status_code == 200
    gw.tables_rows.append({**gw.tables_rows[0], "table_name": "third"})
    pull(client)
    gw.tables_rows.pop()
    assert pull(client)["status"] == "succeeded"
    gw.tables_rows.pop()
    assert pull(client)["failure_category"] == "deletion_limit_exceeded"


def test_conflicting_pagination_and_duplicate_columns_never_publish(warehouse):
    from dataclasses import replace

    client, gw, _, _ = warehouse
    baseline = pull(client)
    poll = gw.poll_query_result
    gw.poll_query_result = lambda **kw: replace(poll(**kw), pages_expected=2, pages_received=[1, 2])
    assert pull(client)["failure_category"] == "incomplete_pagination"
    gw.poll_query_result = poll
    gw.tables_rows.append({**gw.tables_rows[0], "data_type": "changed"})
    assert pull(client)["failure_category"] == "duplicate_column"
    assert client.get(BASE).json()["data"]["latest_succeeded_batch_id"] == baseline["batch_id"]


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
