"""Decision 3.A — only a verified delivery may move B_latest."""

import json

import pytest
from sqlalchemy import select
from test_build_sources import compile_project
from test_zone_b_publication import BASE, CATALOG, CONFIG, _warehouse, pull, trigger
from test_zone_b_publication import auto_warehouse as auto_warehouse

from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.warehouse import snapshot_store
from semantica_agent.modules.warehouse.models import DtbPullBatch, DtbPullConfig
from semantica_agent.modules.warehouse.usecases import reconcile_delivered_batches


def deliver(client):
    state = client.app.state
    return snapshot_store.deliver_pending(state.engine, state.settings)


def reconcile(client):
    state = client.app.state
    return reconcile_delivered_batches(state.engine, state.settings)


def single_import(client, batch, monkeypatch):
    import sys

    monkeypatch.setattr(snapshot_store, "Settings", lambda: client.app.state.settings)
    monkeypatch.setattr(
        sys, "argv", ["snapshot_store", "proj_dw", batch["batch_id"], batch["manifest_sha256"]]
    )
    snapshot_store.main()


def assert_hidden(client, batch):
    path = CATALOG.replace("catalog-tree", "tables/" + batch["table_fqns"][0])
    for url in (CATALOG, path, path + "/lineage-graph"):
        response = client.get(url, params={"batch_id": batch["batch_id"]})
        assert response.status_code == 404, response.text


@pytest.fixture
def default_project(migrated_settings_factory, tmp_path):
    yield from _warehouse(migrated_settings_factory, tmp_path, configure=False)


def test_first_default_pull_recovers_after_importer_restart(default_project, monkeypatch, capsys):
    import sqlite3
    import sys

    from sqlalchemy import event

    from semantica_agent.db.engine import create_db_engine

    client, _, sessions, root = default_project
    batch = trigger(client)
    assert batch["snapshot_status"] == "staged_readonly" and not batch["build_job_id"]
    assert_hidden(client, batch)
    assert reconcile(client) == 0
    assert confirm(client, batch).json()["code"] == "SNAPSHOT_NOT_DELIVERED"
    assert not root.exists() and config(client)["current_batch_id"] is None
    expected = [{key: batch[key] for key in ("batch_id", "manifest_sha256")}]
    # The independent CLI has SELECT access to just the four snapshot input tables.
    engine = create_db_engine(client.app.state.settings.database_url)
    allowed = {"projects", "dtb_pull_configs", "dtb_pull_batches", "zone_b_table_snapshots"}

    @event.listens_for(engine, "connect")
    def restrict_importer(connection, _):
        connection.execute("PRAGMA query_only = ON")

        def read_only(action, table, *_):
            if action == sqlite3.SQLITE_READ and table not in allowed:
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        connection.set_authorizer(read_only)

    monkeypatch.setattr(snapshot_store, "Settings", lambda: client.app.state.settings)
    monkeypatch.setattr(snapshot_store, "create_db_engine", lambda url: engine)
    monkeypatch.setattr(sys, "argv", ["snapshot_store", "--sync-pending"])
    snapshot_store.main()
    assert json.loads(capsys.readouterr().out) == expected
    assert deliver(client) == expected
    assert client.get(BASE).json()["data"]["items"][0]["manual_recovery_allowed"]
    assert config(client)["current_batch_id"] is None
    assert_hidden(client, batch)
    with sessions() as db:
        assert not db.scalar(select(BackgroundJob).filter_by(kind="s07_build"))
    assert reconcile(client) == 1
    assert reconcile(client) == 0 and deliver(client) == []
    assert config(client)["current_batch_id"] == batch["batch_id"]
    with sessions() as db:
        job = db.scalars(select(BackgroundJob).filter_by(kind="s07_build")).one()
        assert job.state == "pending_dispatch"


@pytest.mark.parametrize(
    "field,value",
    [("error_code", "DTB_FAILED"), ("failure_category", "truncated_or_count_mismatch")],
)
def test_failed_batch_rejected_by_all_importers(auto_warehouse, field, value, monkeypatch):
    client, _, sessions, root = auto_warehouse
    batch = trigger(client)
    with sessions.begin() as db:
        setattr(db.get(DtbPullBatch, batch["batch_id"]), field, value)
    assert deliver(client) == [] and reconcile(client) == 0
    with pytest.raises(SystemExit):
        single_import(client, batch, monkeypatch)
    assert confirm(client, batch).json()["code"] == "SNAPSHOT_BLOCKED"
    assert not root.exists() and config(client)["current_batch_id"] is None
    with sessions() as db:
        assert not db.scalar(select(BackgroundJob).filter_by(kind="s07_build"))


@pytest.mark.parametrize("tighten", [{"max_table_drop_ratio": 0.1}, {"max_deletions": 2}])
def test_tightening_policy_after_staging_persists_breaker(auto_warehouse, tighten):
    client, gateway, _, _ = auto_warehouse
    template = gateway.tables_rows[0]
    relaxed = dict(CONFIG, max_table_drop_ratio=0.5, max_column_drop_ratio=0.5)
    assert client.put(BASE + "/config", json=relaxed).is_success
    gateway.tables_rows = rows(template, [1] * 10)
    first = pull(client)
    gateway.tables_rows = rows(template, [1] * 7)
    batch = trigger(client)
    assert not batch["error_code"] and deliver(client)
    assert client.put(BASE + "/config", json={**relaxed, **tighten}).is_success
    assert confirm(client, batch).json()["code"] == "CIRCUIT_BREAKER_TRIGGERED"
    held = client.get(BASE).json()["data"]["items"][0]
    assert held["failure_category"] == "circuit_breaker" and not held["manual_recovery_allowed"]
    assert not held["build_job_id"] and reconcile(client) == 0
    if "max_table_drop_ratio" in tighten:
        assert held["integrity_checks"]["circuit_breaker_detail"]["after"] == 7
    assert config(client)["current_batch_id"] == first["batch_id"]


def test_permission_revoked_during_verification(auto_warehouse, monkeypatch):
    from semantica_agent.modules.iam.models import IamRole

    client, _, sessions, _ = auto_warehouse
    batch = trigger(client)
    assert deliver(client)
    verify = snapshot_store.verify

    def revoke(*args):
        verify(*args)
        with sessions.begin() as db:
            db.get(IamRole, "admin").permissions_json = "[]"

    monkeypatch.setattr(snapshot_store, "verify", revoke)
    assert confirm(client, batch).status_code == 403
    assert reconcile(client) == 0
    with sessions() as db:
        assert db.get(DtbPullConfig, "proj_dw").current_batch_id is None
        assert not db.scalar(select(BackgroundJob).filter_by(kind="s07_build"))


def test_ten_percent_removal_releases_automatically(auto_warehouse):
    from test_build_incremental import execute, submit

    from semantica_agent.modules.builds.events import drain

    client, gateway, _, _ = auto_warehouse
    state = client.app.state
    url = "/api/v1/builds/proj_dw/jobs"
    gateway.tables_rows = rows(gateway.tables_rows[0], [1] * 10)
    pull(client)
    execute(client, submit(client, "full", url))
    before = client.get(url).json()["data"]["current"]
    gateway.tables_rows.pop()
    batch = trigger(client)
    assert batch["snapshot_status"] == "staged_readonly" and not batch["error_code"]
    assert deliver(client) and reconcile(client) == 1
    job = client.get(BASE).json()["data"]["items"][0]["build_job_id"]
    drain(state.engine, state.settings)
    execute(client, job)
    page = client.get(url, params={"job_id": job}).json()["data"]
    assert page["current"]["job_id"] == job and page["current"]["stage"] == "published"
    assert page["current"]["graph_count"] < before["graph_count"]
    assert page["current"]["b_version"] == batch["batch_id"]
    assert page["current"]["release_id"] != before["release_id"]


def config(client):
    return client.get(BASE).json()["data"]["config"]


def confirm(client, batch):
    return client.post(f"{BASE}/batches/{batch['batch_id']}/confirm-import")


def test_default_delivery_and_alignment(auto_warehouse):
    client, gateway, sessions, root = auto_warehouse
    first = pull(client)
    assert first["snapshot_status"] == "imported"
    assert config(client)["current_batch_id"] == first["batch_id"]
    policy = client.put(
        "/api/v1/distillation/proj_dw/governance/policy",
        json=dict(
            auto_alignment_enabled=True,
            auto_alignment_actor_user_id=first["triggered_by_user_id"],
            auto_alignment_daily_cap=3,
        ),
    )
    assert policy.is_success, policy.text
    gateway.tables_rows.append(dict(gateway.tables_rows[0], column_name="extra"))
    batch = pull(client)
    assert batch["snapshot_status"] == "imported" and batch["build_status"] == "pending_dispatch"
    assert config(client)["current_batch_id"] == batch["batch_id"]
    directory = root / batch["manifest_sha256"]
    assert json.loads((directory / "manifest.json").read_text())["batch_id"] == batch["batch_id"]
    assert all(not path.stat().st_mode & 0o222 for path in directory.iterdir())
    assert confirm(client, batch).json()["data"]["build_job_id"] == batch["build_job_id"]
    with sessions() as db:
        job = db.get(BackgroundJob, batch["build_job_id"])
        assert job.kind == "s07_build" and job.state == "pending_dispatch"
        alignment = db.scalars(
            select(BackgroundJob).filter_by(kind="evolution.auto_alignment")
        ).one()
        assert alignment.input_version == batch["batch_id"]


def rows(template, sizes):
    return [
        dict(template, table_name=f"t{i}", column_name=f"col{n}", seq_no=n + 1)
        for i, size in enumerate(sizes)
        for n in range(size)
    ]


@pytest.mark.parametrize(
    ("sizes", "metric", "before", "after", "limit"),
    [
        ([20], "tables", 2, 1, 0.1),
        ([8, 8], "columns", 20, 16, 0.15),
        ([4, 16], "single_table_columns", 10, 4, 0.5),
        ([], "tables", 2, 0, 1.0),
    ],
)
def test_breaker_cannot_be_overridden(auto_warehouse, sizes, metric, before, after, limit):
    client, gateway, sessions, root = auto_warehouse
    template = gateway.tables_rows[0]
    if not sizes:
        assert client.put(
            BASE + "/config", json=dict(CONFIG, max_table_drop_ratio=1, max_column_drop_ratio=1)
        ).is_success
    gateway.tables_rows = rows(template, [10, 10])
    first = pull(client)
    gateway.tables_rows = rows(template, sizes)
    held = pull(client)
    assert held["error_code"] == "CIRCUIT_BREAKER_TRIGGERED", held
    table = "hive.air_dw.t0" if metric == "single_table_columns" else None
    assert (table or metric) + "=" in held["error_message"]
    expected = dict(
        metric=metric,
        baseline_batch_id=first["batch_id"],
        table_fqn=table,
        before=before,
        after=after,
        max_drop_ratio=limit,
    )
    assert held["integrity_checks"].get("circuit_breaker_detail") == expected
    with sessions.begin() as db:
        batch = db.get(DtbPullBatch, held["batch_id"])
        checks = json.loads(batch.integrity_checks_json)
        assert checks.pop("circuit_breaker_detail") == expected
        batch.integrity_checks_json = json.dumps(checks)
    legacy = client.get(BASE).json()["data"]["items"][0]
    assert legacy["integrity_checks"]["circuit_breaker_detail"] == expected
    assert held["snapshot_status"] == "staged_readonly" and not held["build_job_id"]
    assert not (root / held["manifest_sha256"]).exists()
    assert config(client)["current_batch_id"] == first["batch_id"]
    assert client.get(CATALOG).json()["data"]["batch_id"] == first["batch_id"]
    detail = client.get(CATALOG.replace("catalog-tree", "tables/hive.air_dw.t1"))
    assert detail.json()["data"]["batch_id"] == first["batch_id"]
    assert compile_project(client, "proj_dw")["b_version"] == first["batch_id"]
    with sessions() as db:
        assert (
            db.scalars(select(BackgroundJob).filter_by(kind="s07_build")).one().job_id
            == first["build_job_id"]
        )
    assert not held["manual_recovery_allowed"] and deliver(client) == []
    if sizes:
        assert_hidden(client, held)
    denied = confirm(client, held)
    assert denied.status_code == 409 and denied.json()["code"] == "CIRCUIT_BREAKER_TRIGGERED"
    assert config(client)["current_batch_id"] == first["batch_id"]
    assert not (root / held["manifest_sha256"]).exists()
    with sessions() as db:
        assert (
            db.scalars(select(BackgroundJob).filter_by(kind="s07_build")).one().job_id
            == first["build_job_id"]
        )


def test_first_empty_collection_and_unrecognized_legacy_reason(auto_warehouse):
    client, gateway, sessions, _ = auto_warehouse
    assert client.get(BASE).json()["data"]["latest_collection_batch"] is None
    gateway.tables_rows = []
    held = trigger(client)
    assert held["integrity_checks"].get("circuit_breaker_detail") == dict(
        metric="tables",
        baseline_batch_id=None,
        table_fqn=None,
        before=0,
        after=0,
        max_drop_ratio=None,
    )
    with sessions.begin() as db:
        batch = db.get(DtbPullBatch, held["batch_id"])
        batch.integrity_checks_json = json.dumps(
            {
                "circuit_breaker_reason": "unexpected upstream",
                "circuit_breaker_detail": {
                    "metric": "tables",
                    "before": 0,
                    "after": 0,
                },
            }
        )
        batch.error_message = "unexpected upstream"
    response = client.get(BASE).raise_for_status()
    assert "unexpected upstream" not in response.text
    latest_item = response.json()["data"]["items"][0]
    assert latest_item["integrity_checks"]["circuit_breaker_reason"] == "tables=0"
    assert latest_item["error_message"] == "tables=0"
    assert latest_item["integrity_checks"]["circuit_breaker_detail"]["metric"] == "tables"

    with sessions.begin() as db:
        batch = db.get(DtbPullBatch, held["batch_id"])
        batch.integrity_checks_json = json.dumps(
            {"circuit_breaker_reason": "unexpected upstream", "circuit_breaker_detail": {}}
        )
        batch.error_message = "unexpected upstream"
    for params in ({}, {"page": 2, "page_size": 1}, {"page": 9, "page_size": 1}):
        resp = client.get(BASE, params=params).raise_for_status()
        assert "unexpected upstream" not in resp.text
        latest_col = resp.json()["data"]["latest_collection_batch"]
        assert latest_col["integrity_checks"]["circuit_breaker_detail"] is None
        assert latest_col["integrity_checks"]["circuit_breaker_reason"] is None
        assert latest_col["error_message"] is None


def test_defaults_validation_and_manual_mode(auto_warehouse, monkeypatch):
    client, _, _, root = auto_warehouse
    saved = config(client)
    assert saved["auto_deliver_and_publish"] and saved["scope_epoch"] == 1
    for key, default in [
        ("max_table_drop_ratio", 0.10),
        ("max_column_drop_ratio", 0.15),
        ("max_single_table_column_drop_ratio", 0.50),
    ]:
        assert saved[key] == default
        for invalid in (-0.01, 1.01, True):
            assert client.put(BASE + "/config", json={**CONFIG, key: invalid}).status_code == 422
    manual = dict(
        CONFIG,
        auto_deliver_and_publish=False,
        max_column_drop_ratio=0,
        current_batch_id="forged",
        scope_epoch=99,
    )
    assert client.put(BASE + "/config", json=manual).is_success
    assert client.put(BASE + "/config", json=CONFIG).is_success
    saved = config(client)
    assert saved["current_batch_id"] is None and saved["scope_epoch"] == 1
    assert saved["max_column_drop_ratio"] == 0 and not saved["auto_deliver_and_publish"]
    old = pull(client)
    batch = pull(client)
    assert batch["snapshot_status"] == "staged_readonly" and not batch["error_code"]
    assert not root.exists() and config(client)["current_batch_id"] is None
    assert confirm(client, old).status_code == 409
    assert batch["manual_recovery_allowed"]
    assert confirm(client, batch).json()["code"] == "SNAPSHOT_NOT_DELIVERED"
    single_import(client, batch, monkeypatch)
    assert confirm(client, batch).json()["data"]["build_job_id"]
    assert config(client)["current_batch_id"] == batch["batch_id"]


def test_small_removal_at_threshold_and_optional_alignment_failure(auto_warehouse, monkeypatch):
    from semantica_agent.modules.distillation.evolution import verification

    client, gateway, _, _ = auto_warehouse
    template = gateway.tables_rows[0]
    gateway.tables_rows = rows(template, [2] * 10)
    first = pull(client)
    assert first["integrity_checks"]["total_columns"] == 20

    def unavailable(*args):
        raise RuntimeError("alignment unavailable")

    monkeypatch.setattr(verification, "enqueue_import_alignment", unavailable)
    gateway.tables_rows = rows(template, [1] + [2] * 8)
    batch = pull(client)
    assert batch["snapshot_status"] == "imported" and batch["build_job_id"]
    assert config(client)["current_batch_id"] == batch["batch_id"]
    gateway.tables_rows = rows(template, [1] + [2] * 7)
    assert pull(client)["error_code"] == "CIRCUIT_BREAKER_TRIGGERED"
    assert pull(client)["error_code"] == "CIRCUIT_BREAKER_TRIGGERED"
    assert config(client)["current_batch_id"] == batch["batch_id"]


def test_overview_resolves_legacy_delivery_without_reviving_reset_scope(auto_warehouse):
    client, _, sessions, _ = auto_warehouse
    first = pull(client)
    latest = pull(client)
    with sessions.begin() as db:
        cfg = db.get(DtbPullConfig, "proj_dw")
        assert cfg.scope_epoch == 1
        cfg.current_batch_id = None
    data = client.get(BASE, params={"page": 2, "page_size": 1}).json()["data"]
    assert data["items"][0]["batch_id"] == first["batch_id"]
    assert data["config"]["current_batch_id"] == latest["batch_id"]
    assert data["latest_collection_batch"]["batch_id"] == latest["batch_id"]
    assert data["latest_collection_batch"]["build_status"] == "pending_dispatch"
    with sessions.begin() as db:
        cfg = db.get(DtbPullConfig, "proj_dw")
        assert cfg.current_batch_id is None
        # A later scope reset (A1 -> B -> A2) at scope_epoch=1 must not revive pre-reset A1.
        reset_row = db.get(DtbPullBatch, latest["batch_id"])
        reset_row.scope_changed = True
        reset_row.snapshot_status = "staged_readonly"
    assert config(client)["current_batch_id"] is None
    with sessions.begin() as db:
        reset_row = db.get(DtbPullBatch, latest["batch_id"])
        reset_row.scope_changed = False
        reset_row.snapshot_status = "imported"
        cfg = db.get(DtbPullConfig, "proj_dw")
        assert cfg.current_batch_id is None
        cfg.scope_epoch += 1
    assert config(client)["current_batch_id"] is None


def test_batch_history_validates_reused_release_and_reports_paused_event(auto_warehouse):
    from test_build_incremental import execute, submit

    from semantica_agent.modules.builds.events import drain

    client, _, sessions, _ = auto_warehouse
    url = "/api/v1/builds/proj_dw/jobs"
    original = pull(client)
    job = submit(client, "full", url)
    execute(client, job)
    current = client.get(url).json()["data"]["current"]
    reused = pull(client)
    drain(client.app.state.engine, client.app.state.settings)
    page = client.get(BASE, params={"page": 2, "page_size": 1}).json()["data"]
    assert page["latest_collection_batch"]["build_status"] == "unchanged"
    assert page["latest_collection_batch"]["build_task_id"] == job
    paused = pull(client)
    invalid = pull(client)
    with sessions.begin() as db:
        event = db.get(BackgroundJob, paused["build_job_id"])
        event.state = "needs_reconcile"
        event.error_code = "ROLLBACK_PAUSED"
        event = db.get(BackgroundJob, invalid["build_job_id"])
        event.state = "succeeded"
        event.result_json = json.dumps({"equivalent_to": paused["build_job_id"]})
    items = {item["batch_id"]: item for item in client.get(BASE).json()["data"]["items"]}
    assert items[original["batch_id"]]["build_status"] == "published"
    alias = items[reused["batch_id"]]
    assert alias["build_status"] == "unchanged" and alias["build_is_current"]
    assert alias["build_job_id"] == reused["build_job_id"] != job
    assert alias["build_task_id"] == job and alias["build_release_id"] == current["release_id"]
    held = items[paused["batch_id"]]
    assert held["build_status"] == "paused" and held["build_error_code"] == "ROLLBACK_PAUSED"
    broken = items[invalid["batch_id"]]
    assert broken["build_status"] == "failed"
    assert not broken["build_is_current"] and not broken["build_task_id"]

    with sessions() as db:
        event = db.get(BackgroundJob, reused["build_job_id"])
        payload = json.loads(event.payload_json)
        result = json.loads(event.result_json)
    for bad_payload, bad_result in [
        (json.dumps({**payload, "manifest_sha256": "0" * 64}), json.dumps(result)),
        (json.dumps({**payload, "scope_hash": "1" * 64}), json.dumps(result)),
        (json.dumps(payload), json.dumps({**result, "extra": True})),
        (json.dumps({**payload, "extra": True}), json.dumps(result)),
        ("{", json.dumps(result)),
        (json.dumps(payload), f'{{"equivalent_to":"bad","equivalent_to":"{job}"}}'),
        (json.dumps(payload), '{"equivalent_to":"\\ud800"}'),
    ]:
        with sessions.begin() as db:
            event = db.get(BackgroundJob, reused["build_job_id"])
            event.payload_json = bad_payload
            event.result_json = bad_result
        items = client.get(BASE).json()["data"]["items"]
        broken = next(item for item in items if item["batch_id"] == reused["batch_id"])
        assert broken["build_status"] == "failed"
        assert broken["build_error_code"] == "BUILD_RELEASE_UNAVAILABLE"
        assert not broken["build_is_current"] and not broken["build_release_id"]

    # Equivalent receipt pointing to a build whose b_version equals the batch itself is invalid.
    with sessions.begin() as db:
        from semantica_agent.modules.builds.models import Build

        event = db.get(BackgroundJob, reused["build_job_id"])
        event.payload_json = json.dumps(payload)
        event.result_json = json.dumps(result)
        build = db.get(Build, job)
        build.b_version = reused["batch_id"]
    items = client.get(BASE).json()["data"]["items"]
    broken = next(item for item in items if item["batch_id"] == reused["batch_id"])
    assert broken["build_status"] == "failed"
    assert broken["build_error_code"] == "BUILD_RELEASE_UNAVAILABLE"
