"""Manual grain is revocable evidence for a single delivered B1, never a B1 edit."""

import json
import os

import pytest
from native_adp_helpers import JOBS, build_release, commit_adp, data, native_files, prepare
from sqlalchemy import event, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session
from test_build_incremental import submit
from test_build_rollback import _rollback_url
from test_pg_store import pg_warehouse as pg_warehouse
from test_postgres_projects import evolution_pg as evolution_pg
from test_postgres_projects import pg as pg
from test_project_pg import BASE, PAYLOAD
from test_sql_variant_admission import _batch, _config
from test_zone_b_publication import warehouse as warehouse
from warehouse_build_helpers import _next

from semantica_agent.modules.builds import rollback, sources, worker
from semantica_agent.modules.builds.views import read_for_search
from semantica_agent.modules.distillation.sql_variant_admission import PinnedZoneBCatalog
from semantica_agent.modules.jobs.usecases import run_claimed_job
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.projects.pg_scope import (
    authorize_evolution_scope,
    authorize_grain_scope,
)
from semantica_agent.modules.warehouse.grain import (
    active_grain_blocks,
    infer_grain_candidates,
    resolve_grain_proof,
)
from semantica_agent.modules.warehouse.models import ZoneBTableSnapshot

URL = "/api/v1/knowledge/proj_dw/zone-b/grain-declarations"
PID = "proj_dw"


def test_0071_postgres_replay_keeps_grain_grants_and_both_scan_keys():
    import io

    from alembic import command

    from semantica_agent.db.migrate import build_alembic_config

    cfg = build_alembic_config("postgresql+psycopg:///db")
    previous, current = "0070_mcp_knowledge_contributions", "0071_zone_bc_reconcile_schema"
    for migrate, revisions, key in (
        (command.upgrade, f"{previous}:{current}", "project_id, reconcile_side"),
        (command.downgrade, f"{current}:{previous}", "project_id"),
    ):
        cfg.output_buffer = io.StringIO()
        migrate(cfg, revisions, sql=True)
        sql = cfg.output_buffer.getvalue()
        assert f"PRIMARY KEY ({key})" in sql
        assert "semantica_evolution.zone_b_grain_declarations FORCE ROW LEVEL SECURITY" in sql
        assert "TO semantica_builder" not in sql


def test_sqlite_grain_migration_keeps_latest_decision_and_never_revives_history(tmp_path):
    from alembic import command
    from sqlalchemy import create_engine, inspect
    from sqlalchemy.exc import IntegrityError

    from semantica_agent.db.migrate import build_alembic_config

    url = f"sqlite:///{tmp_path / 'migration.sqlite'}"
    cfg = build_alembic_config(url)
    previous = "0070_mcp_knowledge_contributions"
    command.upgrade(cfg, previous)
    engine = create_engine(url)
    insert = text("""
        INSERT INTO zone_b_grain_declarations
        (declaration_id, project_id, batch_id, table_fqn, scope_hash, schema_core_hash,
         grain_columns_json, grain_digest, state, confirmed_by_user_id, confirmed_at)
        VALUES (:id, 'p', :id, :name, 's', 'h', '[]', 'd', :state, 'u', :at)
    """)
    with engine.begin() as db:
        for name, decision in (("a", "CONFIRMED"), ("b", "REVOKED")):
            for i, state in enumerate(("CONFIRMED", decision), 1):
                params = dict(id=name + str(i), name=name, state=state, at=f"2026-01-0{i}")
                db.execute(insert, params)
        db.execute(text("""
            INSERT INTO alignment_scans(project_id, inputs, budget, receipt)
            VALUES ('p', '{}', 7, '{}')
        """))
    command.upgrade(cfg, "0071_zone_bc_reconcile_schema")
    with engine.begin() as db:
        assert db.scalar(text("SELECT reconcile_side FROM alignment_scans")) == "c_head"
        assert dict(db.execute(text(
            "SELECT declaration_id, state FROM zone_b_grain_declarations WHERE scope_epoch=1"
        )).all()) == dict(a1="SUPERSEDED", a2="CONFIRMED", b1="SUPERSEDED", b2="REVOKED")
        with pytest.raises(IntegrityError):
            db.execute(insert, dict(id="a3", name="a", state="CONFIRMED", at="2026-01-03"))
        assert inspect(db).has_table("alignment_ignores")
    command.downgrade(cfg, previous)
    with engine.begin() as db:
        assert not inspect(db).has_table("alignment_ignores")
        db.execute(insert, dict(id="a3", name="a", state="CONFIRMED", at="2026-01-03"))
    command.upgrade(cfg, "0071_zone_bc_reconcile_schema")
    from datetime import UTC, datetime

    from semantica_agent.modules.distillation.alignment import AlignmentIgnore, Scan, Target

    with Session(engine) as db, db.begin():
        assert db.get(Scan, ("p", "c_head")).budget == 7
        db.add(Scan(project_id="p", reconcile_side="c_live", inputs={}, budget=3, receipt={}))
        for side in ("c_head", "c_live"):
            identity = dict(project_id="p", reconcile_side=side, target_ref="t",
                            diff_fingerprint="diff")
            now = datetime.now(UTC)
            db.add(Target(**identity, fingerprint=side, target="t", basis="b", inputs={},
                          patch_digest="d", item={}, failed=False, updated_at=now))
            db.add(AlignmentIgnore(**identity, ignore_id=side, ignored_by="u", ignored_at=now))
    with Session(engine) as db:
        assert db.get(Scan, ("p", "c_live")).budget == 3
        assert db.get(Scan, ("p", "c_head")).budget == 7
        for model in (Target, AlignmentIgnore):
            assert set(db.scalars(select(model.reconcile_side))) == {"c_head", "c_live"}
    with pytest.raises(RuntimeError, match="reconcile_side"):
        command.downgrade(cfg, previous)
    engine.dispose()


def _legacy_delivery(tmp_path, *, reset=False, approved="scope", pending=False):
    from datetime import UTC, datetime, timedelta
    from hashlib import sha256

    from alembic import command
    from sqlalchemy import create_engine
    from test_sql_variant_admission import _table

    from semantica_agent.db.migrate import build_alembic_config

    url = f"sqlite:///{tmp_path / 'legacy.sqlite'}"
    cfg = build_alembic_config(url)
    command.upgrade(cfg, "0070_mcp_knowledge_contributions")
    engine = create_engine(url)
    name = "hive.dw.orders"
    start = datetime(2026, 1, 1, tzinfo=UTC)
    with Session(engine) as db, db.begin():
        db.execute(text("""
            INSERT INTO dtb_pull_configs
            (project_id, enabled, baseline_pending, max_deletions, approved_scope_hash,
             cron_expr, timezone, catalog_whitelist_json, include_lineage, sync_dim_index,
             scope_hash, created_at, updated_at)
            VALUES (:pid, 1, :pending, 0, :approved, '0 2 * * *', 'UTC', '[]', 1, 0,
                    'scope', :now, :now)
        """), dict(pid=PID, approved=approved, pending=pending, now=start.isoformat()))
        for i, key in enumerate(("A1", "B", "A2")):
            if key == "B" and not reset:
                continue
            batch = _batch(key, PID, created_at=start + timedelta(days=i),
                           scope_hash="other" if key == "B" else "scope")
            batch.scope_changed = reset and key != "A1"
            table = _table(key, PID, key, name)
            table.columns_json = json.dumps([
                dict(column_name="id", data_type="INT", is_nullable=False,
                     partition_status="non_partition"),
                dict(column_name="dt", data_type="DATE", is_nullable=False,
                     partition_status="partition"),
            ])
            table.partition_columns_json = '["dt"]'
            table.grain_candidates_json = '[]'
            db.add_all([batch, table])
        schema = table.schema_core_hash
        identity = [PID, "A1", name, "scope", schema, "manual", 1, ["id"]]
        digest = sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()
        db.execute(text("""
            INSERT INTO zone_b_grain_declarations
            (declaration_id, project_id, batch_id, table_fqn, scope_hash, schema_core_hash,
             grain_columns_json, grain_digest, state, confirmed_by_user_id, confirmed_at)
            VALUES ('manual', :pid, 'A1', :name, 'scope', :schema, '["id"]', :digest,
                    'CONFIRMED', 'u', :now)
        """), dict(pid=PID, name=name, schema=schema, digest=digest, now=start.isoformat()))
    command.upgrade(cfg, "0071_zone_bc_reconcile_schema")
    proof = dict(source="verified_declaration", table_fqn=name, columns=["id"],
                 schema_core_hash=schema, declaration_id="manual", version=1,
                 grain_digest=digest, affected_refs=["dataset:orders"])
    return engine, dict(
        project_id=PID,
        b_version="A1",
        scope_hash="scope",
        evidence={"dataset:orders": dict(table_ref=name, sources=[])},
        grain_proofs={name: proof},
    )


@pytest.mark.parametrize("change", [dict(reset=True), dict(approved="other"), dict(pending=True)])
def test_0071_isolates_old_scope(tmp_path, change):
    engine, manifest = _legacy_delivery(tmp_path, **change)
    with Session(engine) as db:
        assert db.scalar(text("SELECT state FROM zone_b_grain_declarations")) == "SUPERSEDED"
        assert active_grain_blocks(db, PID, manifest)
        if change.get("reset"):
            # Even a stale CONFIRMED row with the default epoch must fail at read time.
            db.execute(text("UPDATE zone_b_grain_declarations SET state='CONFIRMED'"))
            assert not PinnedZoneBCatalog.from_session(db, PID, "A2").tables[0].grain_candidates
            assert active_grain_blocks(db, PID, manifest)


def test_partition_type_drift_invalidates_manual_grain(tmp_path):
    engine, manifest = _legacy_delivery(tmp_path)
    with Session(engine) as db:
        assert PinnedZoneBCatalog.from_session(db, PID, "A2").tables[0].grain_candidates
        assert not active_grain_blocks(db, PID, manifest)
        table = db.get(ZoneBTableSnapshot, "A2")
        table.columns_json = table.columns_json.replace("DATE", "STRING")
        table.schema_core_hash = "c" * 64
        db.flush()
        assert not PinnedZoneBCatalog.from_session(db, PID, "A2").tables[0].grain_candidates
        assert active_grain_blocks(db, PID, manifest)


def test_matching_native_delivery_keeps_frozen_manual_grain(tmp_path):
    engine, manifest = _legacy_delivery(tmp_path)
    with Session(engine) as db:
        table = db.get(ZoneBTableSnapshot, "A2")
        table.grain_candidates_json = '["id"]'
        table.schema_core_hash = "c" * 64
        db.flush()
        assert not active_grain_blocks(db, PID, manifest)
        table.grain_candidates_json = '["dt"]'
        db.flush()
        assert active_grain_blocks(db, PID, manifest)


def test_invalid_proof_without_refs_blocks_transitive_dependencies(tmp_path):
    engine, manifest = _legacy_delivery(tmp_path, pending=True)
    name, = manifest["grain_proofs"]
    manifest["grain_proofs"][name]["affected_refs"] = []
    manifest["evidence"] = {"dataset:orders": dict(table_ref=name, sources=[])}
    manifest["graph"] = [dict(id="metric:orders", sources=["dataset:orders"])]
    with Session(engine) as db:
        assert set(active_grain_blocks(db, PID, manifest)) == {
            "table:" + name, "dataset:orders", "metric:orders"
        }


def test_corrupted_affected_refs_block_dependents_even_when_declaration_valid_or_epoch_stale(
    tmp_path,
):
    from semantica_agent.modules.warehouse.models import DtbPullConfig

    engine, manifest = _legacy_delivery(tmp_path)
    name, = manifest["grain_proofs"]
    manifest["evidence"] = {"dataset:orders": dict(table_ref=name, sources=[])}
    manifest["graph"] = [dict(id="metric:orders", sources=["dataset:orders"])]
    manifest["grain_proofs"][name]["affected_refs"] = []
    with Session(engine) as db:
        assert {"table:" + name, "dataset:orders", "metric:orders"} <= set(
            active_grain_blocks(db, PID, manifest)
        )
        cfg = db.get(DtbPullConfig, PID)
        cfg.scope_epoch = 2
        db.flush()
        manifest["grain_proofs"][name]["affected_refs"] = ["dataset:other"]
        assert {"dataset:other", "table:" + name, "dataset:orders", "metric:orders"} <= set(
            active_grain_blocks(db, PID, manifest)
        )
    # Unmodeled table must include its own table ref in affected_refs.
    unmodeled = dict(
        project_id=PID,
        b_version="A1",
        scope_hash="scope",
        evidence={},
        graph=[dict(id="table:" + name, zone="B", sources=[])],
        grain_proofs={
            name: dict(manifest["grain_proofs"][name], affected_refs=["table:" + name])
        },
    )
    with Session(engine) as db:
        cfg = db.get(DtbPullConfig, PID)
        cfg.scope_epoch = 1
        db.flush()
        assert not active_grain_blocks(db, PID, unmodeled)
        unmodeled["grain_proofs"][name]["affected_refs"] = []
        assert set(active_grain_blocks(db, PID, unmodeled)) == {"table:" + name}
        unmodeled["grain_proofs"][name]["affected_refs"] = ["dataset:other"]
        assert {"table:" + name, "dataset:other"} <= set(
            active_grain_blocks(db, PID, unmodeled)
        )
        # Valid frozen proofs (modeled and unmodeled) must resolve cleanly via resolve_grain_proof.
        for frozen in (
            manifest["grain_proofs"][name],
            dict(manifest["grain_proofs"][name], affected_refs=["table:" + name]),
        ):
            resolved = resolve_grain_proof(
                db,
                project_id=PID,
                batch_id="A1",
                table_fqn=name,
                scope_hash="scope",
                schema_core_hash=frozen["schema_core_hash"],
                raw_grain_candidates=[],
                frozen_proof=frozen,
            )
            assert resolved is not None and resolved.columns == ["id"]


def test_native_digest_must_match_pinned_database_and_graph(tmp_path):
    engine, manifest = _legacy_delivery(tmp_path)
    name, = manifest["grain_proofs"]
    proof = manifest["grain_proofs"][name]
    native = resolve_grain_proof(None, project_id=PID, batch_id="A1", table_fqn=name,
                                 scope_hash="scope", schema_core_hash=proof["schema_core_hash"],
                                 raw_grain_candidates=["id"])
    proof.update(vars(native))
    with Session(engine) as db:
        assert active_grain_blocks(db, PID, manifest)
        table = db.get(ZoneBTableSnapshot, "A1")
        table.grain_candidates_json = '["id"]'
        db.flush()
        node = dict(id="table:" + name, payload=dict(grain_candidates=[]),
                    schema_core_hash=table.schema_core_hash)
        manifest["graph"] = [node]
        assert active_grain_blocks(db, PID, manifest)
        node["payload"]["grain_candidates"] = ["id"]
        assert not active_grain_blocks(db, PID, manifest)
        node["schema_core_hash"] = "wrong"
        assert active_grain_blocks(db, PID, manifest)
        node["schema_core_hash"] = table.schema_core_hash
        table.schema_core_hash = "wrong"
        db.flush()
        assert active_grain_blocks(db, PID, manifest)


def _empty(warehouse):
    client, gateway, factory, _ = warehouse
    prepare(warehouse)
    for column in gateway.tables_rows:
        column["grain"] = []
    _next(warehouse)
    row, = data(client.get(URL))["items"]
    assert row["raw_grain_candidates"] == []
    with factory() as db:
        uid = db.get(Project, PID).created_by
    item = {k: row[k] for k in ("batch_id", "scope_hash", "schema_core_hash", "table_fqn")}
    return client, uid, dict(item, columns=["order_no"])


def _confirm(client, *items):
    return data(client.post(URL, json=dict(action="confirm", items=items)))["items"]


def _revoke(client, item, key):
    command = dict(item, declaration_id=key, reason="重新核对业务键")
    result, = data(client.post(URL, json=dict(action="revoke", items=[command])))["items"]
    assert result["state"] == "REVOKED"


def _read(client, uid, version=None):
    state = client.app.state
    return read_for_search(
        state.engine, state.settings, PID, uid, version, permission="ask:chat"
    ).manifest


def _with_frozen_declaration(db, manifest, item, uid):
    """Exercise legacy proof verification separately from the proof-free release."""
    name = item["table_fqn"]
    proof = resolve_grain_proof(
        db, project_id=PID, actor_user_id=uid, permission="knowledge:assets",
        raw_grain_candidates=[], batch_id=item["batch_id"], table_fqn=name,
        scope_hash=item["scope_hash"], schema_core_hash=item["schema_core_hash"],
    )
    assert proof is not None
    frozen = dict(
        vars(proof), table_fqn=name, schema_core_hash=item["schema_core_hash"],
        affected_refs=[node["id"] for node in manifest["graph"] if node["zone"] == "C"],
    )
    return dict(manifest, grain_proofs={name: frozen})


def test_same_batch_revocation_and_reconfirmation_preserve_release(warehouse):
    client, uid, item = _empty(warehouse)
    wrong, = _confirm(client, dict(item, schema_core_hash="stale"))
    duplicate, = _confirm(client, dict(item, columns=["order_no"] * 2))
    good, repeated = _confirm(client, item, dict(item, columns=["client_os"]))
    assert repeated["error_code"] == "GRAIN_DUPLICATE_TABLE"
    assert data(client.get(URL))["items"][0]["declaration_id"] == good["declaration_id"]
    assert wrong["error_code"] == "GRAIN_SNAPSHOT_CHANGED"
    assert duplicate["error_code"] == "GRAIN_COLUMNS_INVALID"
    key = good["declaration_id"]
    with warehouse[2]() as db:
        snapshot = db.scalar(select(ZoneBTableSnapshot).filter_by(batch_id=item["batch_id"]))
        assert snapshot.grain_candidates_json == "[]"
        assert snapshot.schema_core_hash == item["schema_core_hash"]
    commit_adp(client, native_files())
    old = build_release(client)
    manifest = _read(client, uid)
    assert not manifest.get("grain_proofs")
    metric = next(ref for ref in manifest["evidence"] if ref.startswith("metric:"))
    assert manifest["evidence"][metric]["sql_eligible"]
    statements = []

    @event.listens_for(client.app.state.engine, "before_cursor_execute")
    def record_sql(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement.lower())

    _revoke(client, item, key)
    assert _read(client, uid) == manifest
    new_key = _confirm(client, item)[0]["declaration_id"]
    assert new_key != key
    assert _read(client, uid, old) == manifest
    event.remove(client.app.state.engine, "before_cursor_execute", record_sql)
    assert not any("knowledge_disables" in sql for sql in statements)


def test_stale_declaration_changes_governance_only(warehouse):
    from copy import deepcopy

    from semantica_agent.modules.builds.policy import restrict
    from semantica_agent.modules.distillation.evolution_models import ZoneBGrainDeclaration
    from semantica_agent.modules.mcp.metadata import _describe

    client, uid, item = _empty(warehouse)
    key = _confirm(client, item)[0]["declaration_id"]
    commit_adp(client, native_files())
    version = build_release(client)
    before = _read(client, uid, version)
    name = item["table_fqn"]
    table = next(row["payload"] for row in before["graph"] if row["kind"] == "table")
    with warehouse[2]() as db:
        frozen = _with_frozen_declaration(db, before, item, uid)
        assert not active_grain_blocks(db, PID, frozen)
    metadata, _ = _describe(frozen, {name: table}, [name])
    described = metadata["tables"][0]
    assert described["raw_grain_candidates"] == []
    assert described["grain"] == ["order_no"]
    assert described["grain_source"] == "verified_declaration"
    refs = frozen["grain_proofs"][name]["affected_refs"]
    left, right = deepcopy(frozen), deepcopy(frozen)
    first = {ref: ["one"] for ref in refs[::2]}
    second = {ref: ["two"] for ref in refs[1::2]}
    restrict(left, first)
    restrict(left, second)
    restrict(right, first | second)
    assert left == right and not left["grain_proofs"]
    with warehouse[2].begin() as db:
        db.get(ZoneBGrainDeclaration, key).state = "STALE"
    after = _read(client, uid, version)
    assert after == before
    with warehouse[2]() as db:
        assert active_grain_blocks(db, PID, frozen)
    metadata, _ = _describe(after, {name: table}, [name])
    assert metadata["tables"][0]["grain"] == []


def test_native_conflict_and_batch_partial_success(warehouse):
    client, gateway, _, _ = warehouse
    prepare(warehouse)
    gateway.tables_rows.extend([
        dict(row, table_name="other_orders", grain=[]) for row in gateway.tables_rows
    ])
    _next(warehouse)
    native, other = data(client.get(URL))["items"]
    assert native["raw_grain_candidates"] == ["order_no"]
    conflict, = _confirm(client, dict(native, columns=["paid_cny"]))
    drift, good = _confirm(
        client, dict(native, scope_hash="obsolete"), dict(other, columns=["order_no"]),
    )
    assert conflict["error_code"] == "GRAIN_B1_CONFLICT"
    assert drift["error_code"] == "GRAIN_SNAPSHOT_CHANGED"
    filtered = data(client.get(URL, params=dict(
        database=other["database_name"], table_name="other", state="CONFIRMED", page_size=1,
    )))
    assert filtered["total"] == filtered["total_pages"] == 1
    assert filtered["items"][0]["declaration_id"] == good["declaration_id"]


@pytest.mark.parametrize("field", ["grain_columns_json", "grain_digest"])
def test_corrupt_declaration_is_isolated_in_page_batch_and_sql(warehouse, field):
    from semantica_agent.modules.distillation.evolution_models import ZoneBGrainDeclaration

    client, gateway, factory, _ = warehouse
    prepare(warehouse)
    gateway.tables_rows = [
        dict(row, table_name=name, grain=[])
        for name in ("eligible_orders", "other_orders") for row in gateway.tables_rows
    ]
    _next(warehouse)
    a, b = [dict(t, columns=["order_no"]) for t in data(client.get(URL))["items"]]
    key = _confirm(client, a)[0]["declaration_id"]
    with factory.begin() as db:
        setattr(db.get(ZoneBGrainDeclaration, key), field, "broken")
    bad, good = _confirm(client, a, b)
    assert bad["error_code"] == "GRAIN_DECLARATION_INVALID"
    assert good["state"] == "CONFIRMED"
    rows = data(client.get(URL))["items"]
    assert [row["state"] for row in rows] == ["INVALID", "CONFIRMED"]
    assert rows[0]["columns"] == []
    for state in ("INVALID", "CONFIRMED"):
        page = data(client.get(URL, params=dict(state=state)))
        assert page["total"] == 1 and page["items"][0]["state"] == state
    with factory() as db:
        catalog = PinnedZoneBCatalog.from_session(
            db, PID, a["batch_id"], actor_user_id=db.get(Project, PID).created_by
        )
        assert not catalog.tables[0].grain_candidates
        assert catalog.tables[1].grain_candidates == (("order_no",),)


def test_revoke_after_recompile_before_switch(warehouse, monkeypatch):
    client, _, item = _empty(warehouse)
    key = _confirm(client, item)[0]["declaration_id"]
    commit_adp(client, native_files())
    job = submit(client, "full", JOBS)
    publish = worker._publish
    reached = []

    def interleave(*args):
        _revoke(client, item, key)
        reached.append(True)
        return publish(*args)

    monkeypatch.setattr(worker, "_publish", interleave)
    state = client.app.state
    assert run_claimed_job(state.engine, job, settings=state.settings) == "succeeded"
    assert reached and data(client.get(JOBS))["current"]


def test_revocation_during_rollback_preserves_verified_release(warehouse, monkeypatch):
    client, uid, item = _empty(warehouse)
    key = _confirm(client, item)[0]["declaration_id"]
    commit_adp(client, native_files())
    old = build_release(client)
    original = _read(client, uid, old)
    monkeypatch.setattr(sources, "_CHUNK_SIZE", 1300)
    new = build_release(client)
    path = _rollback_url(old, JOBS)
    assert not data(client.get(path))["disabled"]
    verify = rollback.verify_published

    def interleave(*args):
        result = verify(*args)
        _revoke(client, item, key)
        return result

    monkeypatch.setattr(rollback, "verify_published", interleave)
    disabled = data(client.post(path, json=dict(expected_release_id=new)))["disabled"]
    assert not disabled
    assert data(client.get(JOBS))["current"]["release_id"] == old
    assert _read(client, uid) == original


def test_snapshot_drift_and_sql_catalog(warehouse):
    client, uid, item = _empty(warehouse)
    factory = warehouse[2]

    def grain():
        with factory() as db:
            catalog = PinnedZoneBCatalog.from_session(db, PID, item["batch_id"], actor_user_id=uid)
            return catalog.tables[0].grain_candidates

    assert not grain()
    first = _confirm(client, item)[0]
    assert grain() == (("order_no",),)
    other = _confirm(client, dict(item, columns=["client_os"]))[0]
    assert first["declaration_id"] != other["declaration_id"]
    assert other["version"] == first["version"] + 1
    assert grain() == (("client_os",),)
    _confirm(client, item)
    commit_adp(client, native_files())
    old = build_release(client)
    original = _read(client, uid, old)
    warehouse[1].tables_rows[1]["data_type"] = "STRING"
    _next(warehouse)
    assert _confirm(client, item)[0]["error_code"] == "GRAIN_SNAPSHOT_CHANGED"
    assert _read(client, uid, old) == original
    current, = data(client.get(URL))["items"]
    assert current["state"] == "CONFIRMED"
    assert current["columns"] == ["order_no"]
    assert current["batch_id"] != item["batch_id"]
    new = build_release(client)
    published = _read(client, uid, new)
    with factory() as db:
        frozen = _with_frozen_declaration(db, published, current, uid)
        proof = frozen["grain_proofs"][item["table_fqn"]]
        assert proof["declaration_id"] == current["declaration_id"]
    _revoke(client, current, current["declaration_id"])
    assert _read(client, uid, new) == published


@pytest.mark.parametrize("legacy", [False, True])
def test_incompatible_grain_is_invalid_for_current_batch_only(warehouse, legacy):
    from hashlib import sha256

    from semantica_agent.modules.distillation.evolution_models import ZoneBGrainDeclaration

    client, uid, item = _empty(warehouse)
    key = _confirm(client, item)[0]["declaration_id"]
    with warehouse[2].begin() as db:
        row = db.get(ZoneBGrainDeclaration, key)
        assert len(row.grain_contract_hash) == 64 and row.scope_epoch == 1
        if legacy:
            row.grain_contract_hash = None
            identity = [PID, item["batch_id"], item["table_fqn"], item["scope_hash"],
                        item["schema_core_hash"], key, 1, item["columns"]]
            encoded = json.dumps(identity, separators=(",", ":")).encode()
            row.grain_digest = sha256(encoded).hexdigest()
    warehouse[1].tables_rows[0]["data_type"] = "BIGINT"
    _next(warehouse)
    invalid, = data(client.get(URL, params=dict(state="INVALID")))["items"]
    assert invalid["declaration_id"] == key
    with warehouse[2]() as db:
        catalog = PinnedZoneBCatalog.from_session(db, PID, invalid["batch_id"], actor_user_id=uid)
        assert not catalog.tables[0].grain_candidates
    replacement = _confirm(client, dict(invalid, columns=["client_os"]))[0]
    assert replacement["version"] == 2
    _revoke(client, invalid, replacement["declaration_id"])
    warehouse[1].tables_rows[0]["data_type"] = "STRING"
    _next(warehouse)
    current, = data(client.get(URL))["items"]
    assert current["state"] == "REVOKED"
    assert current["declaration_id"] == replacement["declaration_id"]


def test_new_declaration_survives_0070_round_trip(warehouse):
    from alembic import command

    from semantica_agent.db.migrate import build_alembic_config

    client, _, item = _empty(warehouse)
    initial, = _confirm(client, item)
    cfg = build_alembic_config(client.app.state.settings.database_url)
    command.downgrade(cfg, "0070_mcp_knowledge_contributions")
    command.upgrade(cfg, "0071_zone_bc_reconcile_schema")
    assert data(client.get(URL))["items"][0]["columns"] == item["columns"]
    assert _confirm(client, item) == [initial]
    from semantica_agent.modules.warehouse.models import DtbPullConfig

    with warehouse[2].begin() as db:
        db.get(DtbPullConfig, PID).scope_epoch += 1
    with pytest.raises(RuntimeError, match="scope_epoch"):
        command.downgrade(cfg, "0070_mcp_knowledge_contributions")


def test_scope_round_trip_fences_declaration_and_old_proof(warehouse):
    from test_zone_b_publication import BASE, CONFIG

    from semantica_agent.modules.warehouse.models import DtbPullConfig

    client, uid, item = _empty(warehouse)
    _confirm(client, item)
    commit_adp(client, native_files())
    manifest = _read(client, uid, build_release(client))
    with warehouse[2]() as db:
        manifest = _with_frozen_declaration(db, manifest, item, uid)
    for scope in (["hive.air_dw"], ["hive"]):
        data(client.put(BASE + "/config", json=dict(
            CONFIG, catalog_whitelist=scope, confirm_scope_change=True
        )))
        assert client.get(URL).status_code == 409
    _next(warehouse)
    with warehouse[2]() as db:
        assert db.get(DtbPullConfig, PID).scope_epoch == 3
        assert active_grain_blocks(db, PID, manifest)
    current, = data(client.get(URL))["items"]
    assert current["scope_hash"] == item["scope_hash"] and current["state"] == "UNCONFIRMED"
    _confirm(client, dict(current, columns=item["columns"]))
    assert data(client.get(URL))["items"][0]["state"] == "CONFIRMED"


def test_damaged_frozen_proofs_and_unknown_authorization_block(warehouse):
    from semantica_agent.modules.warehouse.models import DtbPullConfig

    client, uid, item = _empty(warehouse)
    _confirm(client, item)
    commit_adp(client, native_files())
    manifest = _read(client, uid, build_release(client))
    name = item["table_fqn"]
    with warehouse[2]() as db:
        manifest = _with_frozen_declaration(db, manifest, item, uid)
    proof = manifest["grain_proofs"][name]
    args = {k: v for k, v in item.items() if k != "columns"}
    from semantica_agent.modules.warehouse.grain import _declarations, _verified_columns

    with warehouse[2]() as db:
        assert not active_grain_blocks(db, PID, manifest)
        builder_row = db.execute(_declarations(PID, item["batch_id"], item["scope_hash"])).one()
        assert not {"scope_epoch", "grain_contract_hash", "grain_columns_json"}.intersection(
            builder_row._mapping
        )
        def builder_columns(columns):
            return _verified_columns(
                builder_row, builder_row, builder_row.current_epoch, frozen=columns
            )

        assert builder_columns(item["columns"]) == item["columns"]
        for change in (dict(columns=None), dict(columns=[]), dict(columns=["order_no"] * 2),
                       dict(source="verified_b1"), dict(source=None), dict(version=True),
                       dict(schema_core_hash="wrong"), dict(table_fqn="other")):
            damaged = dict(proof, **change)
            if "columns" in change:
                assert builder_columns(damaged["columns"]) is None
            assert active_grain_blocks(db, PID, dict(manifest, grain_proofs={name: damaged}))
            assert resolve_grain_proof(db, project_id=PID, raw_grain_candidates=[],
                                       frozen_proof=damaged, **args) is None
        cfg = db.get(DtbPullConfig, PID)
        cfg.scope_epoch += 1
        assert active_grain_blocks(db, PID, dict(
            manifest, grain_proofs={name: dict(proof, columns=None)}
        ))
        cfg.scope_epoch -= 1
        cfg.approved_scope_hash = "other"
        for missing in (False, True):
            if missing:
                db.delete(cfg)
            db.flush()
            assert active_grain_blocks(db, PID, manifest)
            assert resolve_grain_proof(db, project_id=PID, raw_grain_candidates=[], **args) is None


def test_unknown_partition_blocks_manual_catalog(warehouse):
    client, uid, item = _empty(warehouse)
    _confirm(client, item)
    with warehouse[2]() as db:
        table = db.scalar(select(ZoneBTableSnapshot).filter_by(batch_id=item["batch_id"]))
        columns = json.loads(table.columns_json)
        columns[0]["partition_status"] = "unknown"
        table.columns_json = json.dumps(columns)
        db.flush()
        catalog = PinnedZoneBCatalog.from_session(db, PID, item["batch_id"], actor_user_id=uid)
        assert not catalog.tables[0].grain_candidates


def test_native_grain_takes_precedence_and_epoch_fences_manual_proofs(warehouse):
    from semantica_agent.modules.warehouse.models import DtbPullConfig

    client, uid, item = _empty(warehouse)
    _confirm(client, item)
    for row in warehouse[1].tables_rows:
        row["grain"] = item["columns"]
    _next(warehouse)
    commit_adp(client, native_files())
    manifest = _read(client, uid, build_release(client))
    from semantica_agent.modules.mcp.metadata import _describe

    name = item["table_fqn"]
    table = next(row["payload"] for row in manifest["graph"] if row["kind"] == "table")
    metadata, _ = _describe(manifest, {name: table}, [name])
    assert metadata["tables"][0]["grain_source"] == "verified_b1"
    with warehouse[2].begin() as db:
        db.get(DtbPullConfig, PID).scope_epoch += 1
    assert data(client.get(URL))["items"][0]["state"] == "UNCONFIRMED"


def test_static_suggestions_and_join_uniqueness_are_independent():
    from test_mapping_physical import JOIN, _air, _tables

    from semantica_agent.modules.semantics.physical import check_physical
    from semantica_agent.modules.warehouse.grain import GrainProof

    table = ZoneBTableSnapshot(columns_json=json.dumps([
        {"column_name": c} for c in ("order_id", "day", "platform", "account")
    ]))
    suggestions = infer_grain_candidates(table, [
        "select day, platform from t group by day, platform",
        "select row_number() over (partition by account order by day) from t",
        "merge into t x using s y on x.platform=y.platform when matched then delete",
    ])
    assert suggestions == [["order_id"], ["day", "platform"], ["account"], ["platform"]]
    items, rows = _air()
    raw = _tables(rows)
    empty = _tables([dict(r, grain=[]) for r in rows])
    proofs = {k: GrainProof("verified_declaration", json.loads(t.grain_candidates_json))
              for k, t in raw.items()}
    check_physical(items, empty, {}, grain_proofs=proofs)
    assert items["dataset:air.sales"].sql_eligible
    assert not items[JOIN].sql_eligible and "唯一" in " ".join(items[JOIN].issues)


def _assert_grain_isolation(runtime, uid, ask_uid, key):
    from datetime import UTC, datetime

    from semantica_agent.core.errors import AppError
    from semantica_agent.modules.distillation.evolution_models import (
        ProjectDailyBudget,
        ProjectEvolutionPolicy,
        ZoneBGrainDeclaration,
    )

    with Session(runtime) as db, db.begin():
        authorize_evolution_scope(db, project_id=PID, actor_user_id=uid, action="write")
        db.add(ProjectDailyBudget(project_id=PID, budget_date="today"))
    for write, actor, permission in [(False, ask_uid, "ask:chat"), (True, uid, "knowledge:assets")]:
        with Session(runtime) as db, db.begin():
            with pytest.raises(AppError):
                authorize_grain_scope(
                    db, project_id=PID, actor_user_id=uid, permission="distill:manage", write=True
                )
            authorize_grain_scope(
                db, project_id=PID, actor_user_id=actor, permission=permission, write=write
            )
            authorize_grain_scope(db, project_id=PID, actor_user_id=actor, permission=permission)
            assert db.scalar(text("SELECT current_setting('semantica.grain_scope')")) == (
                "write" if write else "read"
            )
            assert not db.scalar(text("SELECT current_setting('semantica.evolution_scope',true)"))
            for model, fields in [(ProjectEvolutionPolicy, {}),
                                  (ProjectDailyBudget, dict(budget_date="tomorrow"))]:
                assert not db.scalars(select(model)).all()
                assert db.execute(model.__table__.update().values(project_id=PID)).rowcount == 0
                with pytest.raises(DBAPIError) as error, db.begin_nested():
                    db.execute(model.__table__.insert().values(project_id=PID, **fields))
                assert error.value.orig.sqlstate == "42501"
            declaration = db.get(ZoneBGrainDeclaration, key)
            assert declaration.state == "CONFIRMED"
            if not write:
                table = ZoneBGrainDeclaration.__table__
                assert db.execute(table.update().values(state="STALE")).rowcount == 0
                with pytest.raises(DBAPIError) as error, db.begin_nested():
                    db.execute(table.insert().values(
                        project_id=PID, declaration_id="not_allowed", batch_id="other",
                        scope_hash="x", schema_core_hash="x", table_fqn="other",
                        grain_columns_json="[]", grain_digest="x", state="CONFIRMED",
                        confirmed_by_user_id=actor, confirmed_at=datetime.now(UTC),
                    ))
                assert error.value.orig.sqlstate == "42501"
        with Session(runtime) as db, db.begin():
            assert not db.scalars(select(ZoneBGrainDeclaration)).all()
            assert not db.scalar(text("SELECT current_setting('semantica.grain_scope',true)"))
            with pytest.raises(RuntimeError), db.begin_nested():
                authorize_grain_scope(
                    db, project_id=PID, actor_user_id=actor, permission=permission
                )
                raise RuntimeError("abort read")
            assert not db.scalars(select(ZoneBGrainDeclaration)).all()
            assert not db.scalars(select(ProjectEvolutionPolicy)).all()
            assert not db.scalars(select(ProjectDailyBudget)).all()


real_pg = pytest.mark.skipif(not os.getenv("SEMANTICA_TEST_PG_BIN"), reason="requires PG tools")


@real_pg
def test_pg_assets_only_http_and_migration_replay(pg, evolution_pg):
    from alembic import command
    from test_sql_variant_admission import _table

    from semantica_agent.db.migrate import build_alembic_config
    from semantica_agent.modules.iam.models import IamRole

    client, admin, url, member, uid = pg
    _, _, runtime, _ = evolution_pg
    pid = "grain_member"
    endpoint = URL.replace(PID, pid)
    data(client.post(BASE, json=dict(
        PAYLOAD, id=pid, type="warehouse", default_dialect="Doris",
        initial_members=[dict(user_id=uid, role_id="user")],
    )))
    with Session(runtime) as db, db.begin():
        batch = _batch("member_batch", pid)
        batch.triggered_by_user_id = uid
        db.add(batch)
        db.flush()
        db.add(_config(pid))
        table = _table("member_table", pid, batch.batch_id, "hive.dw.member")
        table.columns_json = json.dumps([dict(column_name="order_id", data_type="int",
                                              partition_status="non_partition", is_nullable=False)])
        table.grain_candidates_json = "[]"
        db.add(table)
        role = db.get(IamRole, "user")
        original = role.permissions_json
        role.permissions_json = '["knowledge:assets"]'
    try:
        item, = data(client.get(endpoint, headers=member))["items"]
        item["columns"] = ["order_id"]
        payload = dict(action="confirm", items=[item])
        confirmed, = data(client.post(endpoint, headers=member, json=payload))["items"]
        item.update(declaration_id=confirmed["declaration_id"], reason="revoked")
        payload["action"] = "revoke"
        result, = data(client.post(endpoint, headers=member, json=payload))["items"]
        assert result["state"] == "REVOKED"
        with Session(runtime) as db, db.begin():
            db.get(IamRole, "user").permissions_json = '["distill:manage"]'
        assert client.get(endpoint, headers=member).status_code == 403
        for action in ("confirm", "revoke"):
            payload["action"] = action
            assert client.post(endpoint, headers=member, json=payload).status_code == 403
    finally:
        with Session(runtime) as db, db.begin():
            db.get(IamRole, "user").permissions_json = original
    cfg = build_alembic_config(url("migration"))
    command.downgrade(cfg, "0065_evolution_foundation")
    with admin.connect() as db:
        assert set(db.scalars(text("""
            SELECT policyname FROM pg_policies WHERE schemaname='semantica_evolution'
              AND tablename='zone_b_grain_declarations'
        """))) == {"evolution_builder_read", "evolution_project_scope"}
    command.upgrade(cfg, "head")
    command.stamp(cfg, "0065_evolution_foundation")
    command.upgrade(cfg, "head")
    row, = data(client.get(endpoint))["items"]
    assert row["state"] == "REVOKED" and row["declaration_id"] == item["declaration_id"]


@real_pg
def test_pg_grain_consumers_ledger_join_promotion_and_distillation(
    pg, evolution_pg, monkeypatch, tmp_path
):
    import test_join_proofs as joins
    import test_mapping_ledger as mapping
    from native_air import MODEL, air_docs, air_tree, reviewed

    from semantica_agent.modules.builds.join_guard import join_blocks
    from semantica_agent.modules.iam.models import IamRole
    from semantica_agent.modules.semantics.ledger import analyze, require_promotions
    from semantica_agent.modules.warehouse.models import DtbPullBatch

    _, _, _, member, member_uid = pg
    client, _, runtime, _ = evolution_pg
    pid = "proj_air"
    state = client.app.state
    settings = state.settings.model_copy(update={"zone_a_snapshot_root": tmp_path})
    monkeypatch.setitem(state._state, "settings", settings)
    monkeypatch.setitem(state._state, "engine", runtime.execution_options(zone_a_root=tmp_path))
    data(
        client.post(
            BASE,
            json=dict(
                PAYLOAD,
                id=pid,
                type="warehouse",
                default_dialect="Doris",
                initial_members=[dict(user_id=member_uid, role_id="user")],
            ),
        )
    )
    with Session(runtime) as db:
        uid = db.get(Project, pid).created_by
    endpoint = URL.replace(PID, pid)
    docs = air_tree()
    columns = {ds["source"]: ds["nonportable_extensions"][0]["data"]["grain"]
               for ds in docs[MODEL]["datasets"]}
    parse = mapping.parse_zone_b_tables

    def empty_grain(raw_rows, whitelist):
        return parse(raw_rows=[dict(r, grain=[]) for r in raw_rows], whitelist=whitelist)

    monkeypatch.setattr(mapping, "parse_zone_b_tables", empty_grain)

    def deliver(n):
        mapping.seed_b1(runtime, uid, n)
        with Session(runtime) as db, db.begin():
            batch = db.get(DtbPullBatch, f"b{n}")
            batch.snapshot_status = "imported"
            if n == 1:
                db.add(_config(pid, scope_hash=batch.scope_hash))
            batch.manifest_sha256 = str(n) * 64
        items = data(client.get(endpoint))["items"]
        assert len(items) == len(columns) and all(not t["raw_grain_candidates"] for t in items)
        for t in items:
            t["columns"] = columns[t["table_fqn"]]
        results = data(client.post(endpoint, json=dict(action="confirm", items=items)))["items"]
        assert all(r["state"] == "CONFIRMED" for r in results), results

    deliver(1)
    reviewed(client, pid, air_docs())
    metric = "metric:air__refund_ticket_cnt"
    detail = data(client.get(mapping.ZONE + "/entities", params=dict(entity_ref=metric)))
    assert detail["selected_entity"]["sql_eligible"]
    # Start each consumer in a fresh transaction so no preceding authorization can mask a gap.
    scope = dict(actor_user_id=uid, grain_permission="distill:manage")
    with Session(runtime) as db:
        from test_sql_variant_admission import evidence, prove_sql_variant

        pinned = PinnedZoneBCatalog.from_session(db, pid, "b1", **scope)
        assert all(t.grain_candidates for t in pinned.tables)
        sales = docs[MODEL]["datasets"][0]["source"]
        variant = evidence(
            "SUM(refund_ticket_cnt)", source_table=sales, grain_columns=columns[sales]
        )
        result = prove_sql_variant(variant, pinned)
        assert result.is_admitted, result.blockers
    with Session(runtime) as db:
        graph = analyze(db, db.get(Project, pid), docs, "b1", current_tree=False, **scope)
        assert graph[metric].sql_eligible
    with Session(runtime) as db:
        require_promotions(
            db, db.get(Project, pid), [], "b1", dict(promotions=[metric], changed_keys=[]), **scope
        )
    monkeypatch.setattr(joins, "PID", pid)
    monkeypatch.setattr(joins, "ZONE", mapping.ZONE)
    monkeypatch.setattr(joins, "QUEUE", "/api/v1/distillation/proj_air")
    digest, _ = joins.approved(client)
    proof = joins.ledger(client)[joins.JOIN]["join_proof"]
    assert proof["report_sha256"] == digest
    # A knowledge:assets-only member submitting a manual JOIN proposal via HTTP passes grain review.
    from semantica_agent.modules.semantics.models import ZoneCFile

    with Session(runtime) as db, db.begin():
        model_row = db.scalar(select(ZoneCFile).filter_by(project_id=pid, file_path=MODEL))
        commit_sha, yaml_content = model_row.commit_sha, model_row.yaml_content
        role = db.get(IamRole, "user")
        original_perms = role.permissions_json
        role.permissions_json = '["knowledge:assets"]'
    try:
        manual_detail = data(
            client.post(
                "/api/v1/distillation/proj_air/proposals",
                headers=member,
                json=dict(
                    title="Manual join with D2 grain",
                    summary="Verify knowledge:assets-only manual proposal join report",
                    source="manual",
                    files=[
                        dict(
                            file_path=MODEL,
                            operation="update",
                            base_commit=commit_sha,
                            yaml_content=yaml_content.replace(
                                "description: ", "description: 复核", 1
                            ),
                        )
                    ],
                ),
            )
        )
        assert manual_detail["join_reports"][joins.JOIN]["report_sha256"] == digest
        assert not manual_detail["join_reports"][joins.JOIN].get("error")
    finally:
        with Session(runtime) as db, db.begin():
            db.get(IamRole, "user").permissions_json = original_perms
    pinned_view = dict(
        c_commit="older", b_version="b1", manifest_sha256="1" * 64,
        join_proofs={joins.JOIN: proof}, evidence={},
    )
    with Session(state.engine) as db:
        assert not join_blocks(
            db, db.get(Project, pid), pinned_view, actor_user_id=uid, permission="ask:chat"
        )
    deliver(2)
    head = data(client.get(mapping.URL))["commit_sha"]
    change = mapping._remap("b2", head, "refund_ticket_num")
    preview = data(client.post(mapping.URL + "/preview", json=change))
    draft = dict(
        file_path=MODEL, operation="update", base_commit=preview["base_commit"],
        yaml_content=preview["yaml_content"], mapping_batch_id="b2", mapping_commit_sha=head,
    )
    assert data(client.post(mapping.ZONE + "/drafts", json=draft))["status"] == "pending_review"


@pytest.fixture
def sandbox_pg(tmp_path_factory, monkeypatch):
    from test_postgres_projects import _sandbox

    for key in list(os.environ):
        if key.startswith("PG"):
            monkeypatch.delenv(key)
    yield from _sandbox(tmp_path_factory)


@real_pg
def test_pg_synthesis_materializes_and_rechecks_manual_grain(pg_warehouse):
    from test_document_snapshots import configure_migration
    from test_sql_variant_integration import TABLE, decide, propose, setup_release

    from semantica_agent.request_budget import ModelBudget

    client = pg_warehouse[0]
    client.app.state.settings = client.app.state.settings.model_copy(
        update={"distillation_require_manual_approval": True}
    )
    configure_migration(client)
    for model in ("qwen-plus", "qwen-max"):
        client.app.state.settings.platform_model_budgets[model] = ModelBudget(
            window=48000, output=4096, margin=1024
        )
    context = setup_release(pg_warehouse, grain=[])
    rows = data(client.get(URL))["items"]
    item = next(t for t in rows if t["table_fqn"] == TABLE)
    assert not item["raw_grain_candidates"]
    declaration, = _confirm(client, dict(item, columns=["EventID"]))
    assert declaration["state"] == "CONFIRMED"
    proposal = propose(pg_warehouse, context)
    assert any(f["file_path"].startswith("semantic_models/") for f in proposal["files"])
    assert proposal["status"] == "pending_review"
    assert data(decide(client, proposal))["status"] == "approved"
    data(client.post(
        "/api/v1/knowledge/proj_dw/zone-c/commits",
        json=dict(proposal_id=proposal["proposal_id"], revision=proposal["current_revision"]),
    ))
    version = build_release(client)
    manifest = _read(client, context[1], version)
    assert not manifest.get("grain_proofs")
    metric = next(r for r in manifest["evidence"] if r.startswith("metric:"))
    assert manifest["evidence"][metric]["sql_eligible"]
    _revoke(client, item, declaration["declaration_id"])
    assert _read(client, context[1], version) == manifest


@real_pg
def test_pg_builder_checks_only_granted_columns_and_hidden_rows_block(
    evolution_pg, warehouse, monkeypatch
):
    from collections import defaultdict

    from semantica_agent.modules.builds import indexes
    from semantica_agent.modules.builds.usecases import compile_manifest
    from semantica_agent.modules.distillation.evolution_models import ProjectEvolutionPolicy
    from semantica_agent.modules.semantics.baselines import parse_file

    client, _, runtime, builder = evolution_pg
    ask_uid = "usr_member_only_1"
    data(
        client.post(
            BASE,
            json=dict(
                PAYLOAD,
                id=PID,
                type="warehouse",
                default_dialect="Doris",
                initial_members=[dict(user_id=ask_uid, role_id="user")],
            ),
        )
    )
    _, _, item = _empty(warehouse)
    name = item["table_fqn"]
    with warehouse[2]() as source:
        table = source.scalar(select(ZoneBTableSnapshot).filter_by(batch_id=item["batch_id"]))
        source.expunge(table)
    with Session(runtime) as db, db.begin():
        uid = db.get(Project, PID).created_by
        batch = _batch(item["batch_id"], PID, scope_hash=item["scope_hash"])
        batch.triggered_by_user_id = uid
        db.add(batch)
        db.flush()
        db.add(_config(PID, scope_hash=item["scope_hash"]))
        db.merge(table)
        authorize_evolution_scope(db, project_id=PID, actor_user_id=uid, action="write")
        db.add(ProjectEvolutionPolicy(project_id=PID, daily_llm_call_budget=42))
    key = _confirm(client, item)[0]["declaration_id"]

    _assert_grain_isolation(runtime, uid, ask_uid, key)
    # Isolate Git, delivery storage and the embedder. Compile against real runtime RLS.
    def delivered(session, settings, project_id, view, nodes):
        view.update(b_version=item["batch_id"], scope_hash=item["scope_hash"])
        nodes["table:" + name] = dict(
            id="table:" + name, zone="B", kind="table", sources=[],
            schema_core_hash=item["schema_core_hash"], payload=dict(table_fqn=name),
        )

    docs = {
        f["file_path"]: parse_file(PID, f["file_path"], f["yaml_content"]) for f in native_files()
    }
    monkeypatch.setattr(sources, "_warehouse", delivered)
    monkeypatch.setattr(sources, "_tree", lambda *_: docs)
    monkeypatch.setattr(sources, "_reviewed_links", lambda *_: defaultdict(set))
    monkeypatch.setattr(indexes, "index_config", lambda *_: dict(backend="postgresql"))
    with Session(runtime) as db:
        body, _ = compile_manifest(
            db, client.app.state.settings, runtime, db.get(Project, PID), None, "full", actor_id=uid
        )
        manifest = _with_frozen_declaration(db, json.loads(body), item, uid)
        proof = manifest["grain_proofs"][name]
        assert proof["declaration_id"] == key
        metric = next(ref for ref in proof["affected_refs"] if ref.startswith("metric:"))
        assert manifest["evidence"][metric]["sql_eligible"]
    # An ask:chat-only member can verify live grain proofs without gaining access to policies.
    with Session(runtime) as db, db.begin():
        authorize_grain_scope(db, project_id=PID, actor_user_id=ask_uid, permission="ask:chat")
        assert not active_grain_blocks(db, PID, manifest)
        assert not db.scalars(select(ProjectEvolutionPolicy)).all()
    # Dirty Session must remain unflushed across PinnedZoneBCatalog.from_session on PostgreSQL.
    with Session(runtime) as db:
        dirty_project = db.get(Project, PID)
        original_name = dirty_project.name
        dirty_project.name = "unflushed_dirty_marker"
        pinned = PinnedZoneBCatalog.from_session(db, PID, item["batch_id"], actor_user_id=uid)
        assert pinned.tables[0].grain_candidates == (("order_no",),)
        assert dirty_project in db.dirty
        with db.no_autoflush:
            assert (
                db.execute(
                    text("SELECT name FROM projects WHERE project_id = :pid"), {"pid": PID}
                ).scalar_one()
                == original_name
            )
        db.rollback()
    with Session(builder) as db, db.begin():
        assert metric in active_grain_blocks(db, PID, manifest)
        authorize_evolution_scope(db, project_id=PID, actor_user_id=uid, action="build")
        assert not active_grain_blocks(db, PID, manifest)
        args = {k: v for k, v in item.items() if k != "columns"}
        assert resolve_grain_proof(
            db, project_id=PID, raw_grain_candidates=[], frozen_proof=proof, **args
        )
        for change in (dict(version=2), dict(declaration_id="missing"), dict(grain_digest="bad"),
                       dict(columns=["paid_cny"]), dict(columns=None), dict(columns=[]),
                       dict(columns=["order_no"] * 2), dict(source="verified_b1")):
            assert active_grain_blocks(
                db, PID, dict(manifest, grain_proofs={name: dict(proof, **change)})
            )
            assert not resolve_grain_proof(db, project_id=PID, raw_grain_candidates=[],
                                           frozen_proof=dict(proof, **change), **args)
        with pytest.raises(DBAPIError), db.begin_nested():
            db.execute(text(
                "SELECT grain_columns_json FROM semantica_evolution.zone_b_grain_declarations"
            ))
    command = dict(item, declaration_id=proof["declaration_id"], reason="重新核对业务键")
    revoked, duplicate = data(
        client.post(URL, json=dict(action="revoke", items=[command, command]))
    )["items"]
    assert revoked["state"] == "REVOKED"
    assert duplicate["error_code"] == "GRAIN_DUPLICATE_TABLE"
    with Session(runtime) as db, db.begin():
        authorize_grain_scope(db, project_id=PID, actor_user_id=ask_uid, permission="ask:chat")
        assert metric in active_grain_blocks(db, PID, manifest)
        assert not db.scalars(select(ProjectEvolutionPolicy)).all()
    with Session(builder) as db, db.begin():
        authorize_evolution_scope(db, project_id=PID, actor_user_id=uid, action="build")
        assert metric in active_grain_blocks(db, PID, manifest)
