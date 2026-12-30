"""S04.3 public migration/import and historical reader boundaries."""

import json
import sys
from contextlib import contextmanager
from hashlib import sha256

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.orm import Session
from test_document_migration import TEST_KEK, _FakeDualModelClient
from test_zone_c_git_commit import _bootstrap_admin_headers, _seed_user_headers

from semantica_agent.app import create_app
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.documents import snapshot_store
from semantica_agent.modules.documents.models import ZoneAMigrationTask
from semantica_agent.modules.documents.snapshots import candidate_bytes

ZONE = "/api/v1/knowledge/proj_kb/zone-a"


def seed(client, settings, project_id="proj_kb"):
    uid, headers = _bootstrap_admin_headers(client, settings)
    client.headers.update(headers)
    r = client.post(
        "/api/v1/projects",
        json=dict(id=project_id, name="知识库", type="knowledge_only", initial_members=[]),
    )
    assert r.status_code == 201, r.text
    configure_migration(client)
    return uid


def put_migration_models(client, *, api_key):
    return client.put(
        "/api/v1/admin/platform-sk",
        json=dict(
            base_url="https://litellm-gateway.internal.corp/v1",
            api_key=api_key,
            secret_action="replace",
            default_distill_model="qwen-plus",
            default_verify_model="qwen-max",
            expected_version=1,
        ),
    )


def configure_migration(client):
    client.app.state.zone_a_migration_client = _FakeDualModelClient()
    r = put_migration_models(client, api_key="local-test-platform-key")
    assert r.status_code == 200, r.text


def stage(client, text="初版", project_id="proj_kb", filename="orders.md"):
    zone = f"/api/v1/knowledge/{project_id}/zone-a"
    md = f"# 订单口径\n有效订单需已出票且非测试单。{text}\n详见规则。\n"
    response = client.post(
        zone + "/documents", files=[("files", (filename, md.encode(), "text/markdown"))]
    )
    item = response.json()["data"]["items"][0]
    result = client.post(f"{zone}/migration-tasks/{item['task_id']}/run")
    assert result.status_code == 200, result.text
    return result.json()["data"]


def deliver(client, settings, task):
    from semantica_agent.modules.documents.snapshot_store import publish

    with create_session_factory(client.app.state.engine)() as s:
        data = candidate_bytes(s, task["project_id"], task["task_id"])
    digest = publish(settings.resolved_zone_a_snapshot_root, data)
    assert digest == task["candidate_manifest_sha256"]
    return digest


def confirm(client, settings, task, headers=None):
    digest = deliver(client, settings, task)
    response = client.post(
        f"/api/v1/knowledge/{task['project_id']}/zone-a/migration-tasks/{task['task_id']}/confirm",
        headers=headers,
        json={"manifest_sha256": digest},
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]


def publish_version(client, settings, text="初版", project_id="proj_kb"):
    return confirm(client, settings, stage(client, text, project_id))


@pytest.fixture
def kb(migrated_settings_factory):
    settings, _ = migrated_settings_factory()
    settings = settings.model_copy(
        update={"credential_master_keys": TEST_KEK, "credential_active_key_version": "v1"}
    )
    with TestClient(create_app(settings)) as client:
        seed(client, settings)
        yield client, settings


@pytest.fixture
def semantic_env(migrated_settings_factory):
    from test_stage1_semantic_v2 import semantic_environment

    settings, _ = migrated_settings_factory()
    with TestClient(create_app(settings)) as client:
        _, headers = _bootstrap_admin_headers(client, settings)
        client.headers.update(headers)
        yield semantic_environment(client)


def stage_semantic(env, kind):
    from test_stage1_semantic_v2 import run
    from test_wave_f_stage1_quarantine import _document

    if kind == "partial":
        task, audit = _document(env)
        assert audit["partial_quarantine"]
    elif kind == "multi":
        env[1].zone_a_max_batch_bytes = 1024
        task, audit = run(env, "a" * 650 + "\n\n" + "b" * 650)
    else:
        task, audit = run(env)
    assert task["stage"] == "staged_candidate", task
    receipt = audit["semantic_audit"]
    assert receipt["protocol"] == "stage1-semantic-v3"
    votes = receipt["verifier_verdicts"]["verifier_1"]
    assert any(k.startswith("doc_cross_piece") for k in votes) == (kind == "multi")
    return task, audit


@contextmanager
def _forbid_batch_queries(engine):
    def forbid_batches(conn, cursor, statement, parameters, context, executemany):
        assert "zone_a_migration_batches" not in statement.lower()

    event.listen(engine, "before_cursor_execute", forbid_batches)
    try:
        yield
    finally:
        event.remove(engine, "before_cursor_execute", forbid_batches)


@pytest.mark.parametrize("kind", ["single", "multi", "partial"])
def test_importer_never_queries_batches(semantic_env, kind, monkeypatch, capsys):
    client, settings, _ = semantic_env
    task, _ = stage_semantic(semantic_env, kind)
    engine = client.app.state.engine
    project, key, digest = task["project_id"], task["task_id"], task["candidate_manifest_sha256"]
    monkeypatch.setattr("semantica_agent.config.Settings", lambda: settings)
    monkeypatch.setattr("semantica_agent.db.engine.create_db_engine", lambda url: engine)
    monkeypatch.setattr(sys, "argv", ["snapshot_store", project, key, digest])

    with _forbid_batch_queries(engine):
        capsys.readouterr()
        snapshot_store.main()
        assert json.loads(capsys.readouterr().out) == {"task_id": key, "manifest_sha256": digest}
        with Session(engine) as db:
            payload = candidate_bytes(db, project, key, verify_batches=False)
        assert sha256(payload).hexdigest() == digest


@pytest.mark.parametrize(
    "fault", ["models", "quorum", "coverage", "keys", "source", "cross", "type"]
)
def test_importer_rejects_invalid_dual_receipt(semantic_env, fault):
    task, audit = stage_semantic(semantic_env, "multi")
    receipt = audit["semantic_audit"]
    votes = receipt["verifier_verdicts"]["verifier_2"]
    source = receipt["source_coverage"][0]["source_id"]
    cross = next(key for key in votes if key.startswith("doc_cross_piece"))
    if fault == "type":
        audit["semantic_audit"] = "corrupted"
    elif fault == "models":
        receipt["verifier_models"][1] = receipt["verifier_models"][0]
    elif fault == "quorum":
        receipt["quorum_required"] = 1
    elif fault == "coverage":
        receipt["source_coverage"] = []
    elif fault == "keys":
        del votes[cross]
    else:
        votes[source if fault == "source" else cross]["verdict"] = "FAIL_BLOCKING"
    engine = semantic_env[0].app.state.engine
    with _forbid_batch_queries(engine), Session(engine) as db:
        row = db.get(ZoneAMigrationTask, task["task_id"])
        row.verification_payload_json = json.dumps(audit)
        with pytest.raises(AppError) as error:
            candidate_bytes(db, row.project_id, row.task_id, verify_batches=False)
        assert error.value.code == "A_SNAPSHOT_MISMATCH"


@pytest.mark.parametrize("fault", ["missing", "downgrade", "wrong_arg_digest"])
def test_importer_cli_blocks_receipt_strip_or_digest_mismatch(semantic_env, fault, monkeypatch):
    client, settings, _ = semantic_env
    task, audit = stage_semantic(semantic_env, "multi")
    engine = client.app.state.engine
    project, key, digest = task["project_id"], task["task_id"], task["candidate_manifest_sha256"]
    if fault == "missing":
        del audit["semantic_audit"]
    elif fault == "downgrade":
        audit["semantic_audit"]["protocol"] = "stage1-semantic-v2"
    if fault != "wrong_arg_digest":
        with Session(engine) as db:
            row = db.get(ZoneAMigrationTask, key)
            row.verification_payload_json = json.dumps(audit)
            db.commit()
    arg_digest = "0" * 64 if fault == "wrong_arg_digest" else digest
    monkeypatch.setattr("semantica_agent.config.Settings", lambda: settings)
    monkeypatch.setattr("semantica_agent.db.engine.create_db_engine", lambda url: engine)
    monkeypatch.setattr(sys, "argv", ["snapshot_store", project, key, arg_digest])

    with _forbid_batch_queries(engine), pytest.raises(SystemExit) as exc:
        snapshot_store.main()
    assert exc.value.code == 2
    assert not (settings.resolved_zone_a_snapshot_root / digest).exists()
    assert not (settings.resolved_zone_a_snapshot_root / arg_digest).exists()


@pytest.mark.parametrize("fault", ["protocol", "ledger", "omitted_wave"])
def test_runtime_requires_frozen_protocol_and_cross_piece_waves(semantic_env, fault):
    task, audit = stage_semantic(semantic_env, "multi")
    with Session(semantic_env[0].app.state.engine) as db:
        row = db.get(ZoneAMigrationTask, task["task_id"])
        batch = row.batches[0]
        if fault == "protocol":
            anchor = json.loads(batch.anchor_json)
            anchor["_execution"]["protocol"] = "stage1-semantic-v2"
            batch.anchor_json = json.dumps(anchor)
        elif fault == "ledger":
            verified = json.loads(batch.verified_json)
            verified["_restriction_ledger"] = {}
            batch.verified_json = json.dumps(verified)
        else:
            for votes in audit["semantic_audit"]["verifier_verdicts"].values():
                del votes[next(key for key in votes if key.startswith("doc_cross_piece"))]
            row.verification_payload_json = json.dumps(audit)
        with pytest.raises(AppError) as error:
            candidate_bytes(db, row.project_id, row.task_id)
        assert error.value.code == "A_SNAPSHOT_MISMATCH"


@pytest.mark.parametrize("case", ["legacy", "historical_v2_dual", "comma_alias"])
def test_importer_preserves_frozen_pre_v3_candidates(kb, case):
    client, _ = kb
    task = stage(client)
    engine = client.app.state.engine
    with Session(engine) as db:
        row = db.get(ZoneAMigrationTask, task["task_id"])
        if case == "historical_v2_dual":
            row.verify_model = "verifier-a,verifier-b"
            payload_obj = json.loads(row.verification_payload_json)
            payload_obj["semantic_audit"] = {
                "protocol": "stage1-semantic-v2",
                "mentions_full": payload_obj["verified_mentions"],
            }
            row.verification_payload_json = json.dumps(payload_obj)
        elif case == "comma_alias":
            row.verify_model = "provider,v1"
        expected = candidate_bytes(db, row.project_id, row.task_id, verify_batches=True)
        db.commit()
    with _forbid_batch_queries(engine), Session(engine) as db:
        actual = candidate_bytes(db, task["project_id"], task["task_id"], verify_batches=False)
    assert actual == expected


@pytest.mark.parametrize("fault", ["plan", "span"])
def test_importer_requires_partial_plan_and_anchored_sources(semantic_env, fault):
    task, audit = stage_semantic(semantic_env, "partial")
    engine = semantic_env[0].app.state.engine
    with _forbid_batch_queries(engine), Session(engine) as db:
        row = db.get(ZoneAMigrationTask, task["task_id"])
        if fault == "plan":
            row.batch_plan_sha256 = None
        else:
            audit["quarantined_sources"][0]["section_id"] = "unknown"
            row.verification_payload_json = json.dumps(audit)
        with pytest.raises(AppError) as error:
            candidate_bytes(db, row.project_id, row.task_id, verify_batches=False)
        assert error.value.code == "A_SNAPSHOT_MISMATCH"


def test_import_must_match_and_is_idempotent(kb):
    client, settings = kb
    task = stage(client)
    assert task["status"] == "migrating" and task["stage"] == "staged_candidate"
    url = f"{ZONE}/migration-tasks/{task['task_id']}"
    assert client.post(url + "/run").json()["data"] == task
    body = {"manifest_sha256": task["candidate_manifest_sha256"]}
    assert client.post(url + "/confirm", json=body).status_code == 409
    deliver(client, settings, task)
    assert client.post(url + "/confirm", json={"manifest_sha256": "0" * 64}).status_code == 409
    detail = ZONE + "/documents/" + task["doc_id"]
    assert client.get(detail).json()["data"]["published_version_id"] is None
    for _ in range(2):
        resp = client.post(url + "/confirm", json=body)
        assert resp.status_code == 200, resp.text
        assert resp.json()["data"]["status"] == "synced"
    d = client.get(detail).json()["data"]
    assert d["published_version_id"] == task["version_id"] and d["effective_version_id"] is None
    assert d["active_version"]["snapshot_sha256"] == task["candidate_manifest_sha256"]
    events = client.get(ZONE + "/snapshots").json()["data"]["events"]
    assert [e["kind"] for e in events] == ["added"]
    assert events[0]["mentions"][0]["normalized_term"] == "有效订单"


def test_version_pinned_lines_and_explicit_withdrawal(kb):
    client, settings = kb
    first = publish_version(client, settings)
    old = stage(client, "过渡版")
    digest = deliver(client, settings, old)
    latest = publish_version(client, settings, "新版")
    assert (
        client.post(
            f"{ZONE}/migration-tasks/{old['task_id']}/confirm", json={"manifest_sha256": digest}
        ).status_code
        == 409
    )
    doc = ZONE + "/documents/" + first["doc_id"]
    params = dict(version_id=first["version_id"], start_line=2, end_line=2)
    d = client.get(doc, params=params).json()["data"]
    assert "初版" in d["lines"][1]["text"] and d["highlighted_range"]["end_line"] == 2
    assert d["published_version_id"] == latest["version_id"]
    assert client.get(doc, params={"section_id": d["lines"][1]["section_id"]}).status_code == 422
    assert (
        client.get(
            doc, params={"version_id": first["version_id"], "section_id": "missing"}
        ).status_code
        == 422
    )
    assert client.get(doc, params={**params, "end_line": 999}).status_code == 422
    assert client.get(doc, params={**params, "version_id": "missing"}).status_code == 404
    r = client.post(
        "/api/v1/projects",
        json=dict(id="proj_other", name="其他", type="knowledge_only", initial_members=[]),
    )
    assert r.status_code == 201, r.text
    assert client.get(doc.replace("proj_kb", "proj_other"), params=params).status_code == 404
    viewer = _seed_user_headers(settings, user_id="usr_other", username="viewer", role_id="user")
    for url in (doc, ZONE + "/snapshots"):
        denied = client.get(url, params=params, headers=viewer)
        assert denied.status_code == 403 and "有效订单" not in denied.text
    for _ in range(2):
        assert client.patch(doc + "/flags", json={"is_deprecated": True}).status_code == 200
    history = client.get(ZONE + "/snapshots").json()["data"]
    assert [e["kind"] for e in history["events"]] == ["added", "revised", "withdrawn"]
    assert not history["active_versions"]
    assert client.get(doc, params=params).status_code == 200
    settings.resolved_zone_a_snapshot_root.rename(
        settings.resolved_zone_a_snapshot_root.with_name("offline")
    )
    unavailable = client.get(doc, params=params)
    assert unavailable.status_code == 404 and unavailable.json()["code"] == "DOC_VERSION_NOT_FOUND"
    assert "新版" not in unavailable.text


def test_incomplete_verification_never_replaces_or_withdraws_published_evidence(kb):
    client, settings = kb
    first = publish_version(client, settings)
    before = client.get(ZONE + "/snapshots").json()["data"]

    class Incomplete(_FakeDualModelClient):
        def verify_structured_candidates(self, **kwargs):
            return {"status": "ok", "verification_diffs": []}

    client.app.state.zone_a_migration_client = Incomplete()
    result = stage(client, "截断回放")
    assert result["status"] == "verify_warning"
    assert not result["candidate_manifest_sha256"]
    assert client.get(ZONE + "/snapshots").json()["data"] == before
    detail = client.get(ZONE + "/documents/" + first["doc_id"]).json()["data"]
    assert detail["published_version_id"] == first["version_id"]


def test_truncated_manifest_and_corrupt_payload_cannot_be_confirmed(kb):
    client, settings = kb
    task = stage(client)
    digest = deliver(client, settings, task)
    target = settings.resolved_zone_a_snapshot_root / digest / "payload.json"
    payload = target.read_bytes()
    target.unlink()
    target.write_bytes(payload[:-1])
    result = client.post(
        f"{ZONE}/migration-tasks/{task['task_id']}/confirm", json={"manifest_sha256": digest}
    )
    assert result.status_code == 409
    assert client.get(ZONE + "/snapshots").json()["data"]["events"] == []
    assert (
        client.get(ZONE + "/documents/" + task["doc_id"]).json()["data"]["published_version_id"]
        is None
    )


@pytest.mark.parametrize("warning", [False, True])
def test_upgrade_rechecks_legacy_mentions_and_can_recover_previous_version(kb, warning):
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from alembic.script import ScriptDirectory

    from semantica_agent.db.migrate import build_alembic_config

    client, settings = kb
    task = stage(client)
    fake = client.app.state.zone_a_migration_client
    if warning:
        fake.force_temporal_warning = True
        assert stage(client, "校验警告")["status"] == "verify_warning"
        fake.force_temporal_warning = False
    calls = len(fake.generate_calls)
    cfg = build_alembic_config(settings.database_url)
    # Replay only the document revisions. Downgrading past project registration
    # would also erase the project's storage identity.
    scripts = ScriptDirectory.from_config(cfg)
    snapshots = scripts.get_revision("0023_zone_a_snapshots").module
    batches = scripts.get_revision("0031_document_batches").module
    with (
        client.app.state.engine.begin() as conn,
        Operations.context(MigrationContext.configure(conn)),
    ):
        batches.downgrade()
        snapshots.downgrade()
        conn.exec_driver_sql(
            "UPDATE zone_a_documents SET published_version_id=?, "
            "migration_status=CASE WHEN latest_version_id=? THEN 'synced' "
            "ELSE migration_status END",
            (task["version_id"], task["version_id"]),
        )
        conn.exec_driver_sql(
            "UPDATE zone_a_document_versions SET migration_status='synced' WHERE version_number=1"
        )
        conn.exec_driver_sql(
            "UPDATE zone_a_migration_tasks SET status='synced' WHERE stage='staged_candidate'"
        )
        snapshots.upgrade()
        batches.upgrade()
    doc = ZONE + "/documents/" + task["doc_id"]
    data = client.get(doc, params={"version_id": task["version_id"]}).json()["data"]
    assert data["published_version_id"] is None
    assert data["latest_task"]["stage"] == "awaiting_restage"
    assert not data["latest_task"]["candidate_manifest_sha256"]
    task = client.post(f"{ZONE}/migration-tasks/{task['task_id']}/run").json()["data"]
    assert task["stage"] == "staged_candidate"
    assert confirm(client, settings, task)["status"] == "synced"
    fake = client.app.state.zone_a_migration_client
    assert len(fake.generate_calls) == calls
    assert len(fake.verify_calls) == calls + 1
    latest = client.get(doc).json()["data"]
    assert latest["published_version_id"] == task["version_id"]
    if warning:
        assert latest["latest_task"]["status"] == "verify_warning"
        assert latest["active_version"]["migration_status"] == "verify_warning"


@pytest.mark.parametrize("outcome", ("timeout", "gateway_error", "success"))
def test_late_worker_failure_does_not_reopen_confirmed_import(kb, monkeypatch, outcome):
    # #39 3b53f16. No late outcome may change a completed import.
    from datetime import timedelta

    from semantica_agent.modules.documents import usecases

    client, settings = kb
    committed = []

    class Late(_FakeDualModelClient):
        def verify_structured_candidates(self, **kwargs):
            client.app.state.zone_a_migration_client = _FakeDualModelClient()
            detail = client.get(f"{ZONE}/documents/{kwargs['doc_id']}").json()["data"]
            url = f"{ZONE}/migration-tasks/{detail['latest_task']['task_id']}/run"
            # A second worker cannot blindly repeat an outstanding external call.
            assert client.post(url).json()["data"]["stage"] == "verifying"
            retry = url.removesuffix("/run") + "/retry"
            assert (
                client.post(retry, params={"reconciled_call_id": kwargs["call_id"]}).status_code
                == 409
            )
            # Advance the operator clock beyond the active call grace period.
            utc = usecases._utc_now
            monkeypatch.setattr(
                usecases,
                "_utc_now",
                lambda now=None: utc(now) if now else utc() + timedelta(minutes=5),
            )
            stalled = client.get(f"{ZONE}/documents/{kwargs['doc_id']}").json()["data"]
            assert stalled["latest_task"]["outstanding_call_id"] == kwargs["call_id"]
            assert client.post(retry).status_code == 409
            assert (
                client.post(retry, params={"reconciled_call_id": kwargs["call_id"]}).status_code
                == 200
            )
            early = client.post(url).json()["data"]
            committed.append(confirm(client, settings, early))
            if outcome == "timeout":
                raise TimeoutError("delayed verification")
            self.fail_verify = outcome == "gateway_error"
            return super().verify_structured_candidates(**kwargs)

    client.app.state.zone_a_migration_client = Late()
    late = stage(client)
    assert len(committed) == 1
    assert late["status"] == "synced" and late["stage"] == "import_confirmed"
    assert late["version_id"] == committed[0]["version_id"]
    assert late["candidate_manifest_sha256"] == committed[0]["candidate_manifest_sha256"]
    assert len(client.get(ZONE + "/snapshots").json()["data"]["events"]) == 1
