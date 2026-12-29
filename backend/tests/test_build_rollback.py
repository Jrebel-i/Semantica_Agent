"""S07.3 exercises real versioned stores and current-pointer rollback."""

import pytest
from test_build_incremental import URL, execute, submit
from test_document_snapshots import confirm, publish_version, stage
from test_document_snapshots import kb as kb
from test_zone_b_publication import warehouse as warehouse

from semantica_agent.modules.builds.indexes import IndexReader


def current(client, url=URL):
    return client.get(url).json()["data"]["current"]["release_id"]


def _first_release(client, settings):
    first = publish_version(client, settings)
    execute(client, submit(client, "full"))
    return first, current(client)


def _two_releases(client, settings):
    _, old = _first_release(client, settings)
    confirm(client, settings, stage(client, "补充", filename="hotel.md"))
    execute(client, submit(client))
    return old, current(client)


def _rollback_url(version, url=URL):
    return url.removesuffix("/jobs") + f"/snapshots/{version}/rollback"


def test_inbox_tracks_inherited_and_replaced_approvals_across_rollback(kb):
    from test_chat_sessions import data
    from test_commit_group_s07_v2 import draft
    from test_review_batch import decision
    from test_snapshot_approval import QUEUE, proposal

    from semantica_agent.modules.builds.events import drain

    client, settings = kb
    _, original = _first_release(client, settings)

    def publish(item):
        key = item["proposal_id"]
        url = f"{QUEUE}/items/{key}"
        approved = data(client.post(url + "/decide", json=decision(item)))
        execute(client, approved["commit_job_id"])
        drain(client.app.state.engine, settings)
        execute(client, data(client.get(url))["build_job_id"])
        return key

    def effective():
        rows = data(client.get(QUEUE + "/inbox"))["items"]
        ids = {r["proposal_id"] for r in rows if r["stage"] == "published"}
        assert ids == {r["proposal_id"] for r in rows if r["status"] == "PUBLISHED_UNVERIFIED"}
        return ids

    first = draft(client, "proj_kb", 1)
    a = publish(first)
    assert effective() == {a}
    b = publish(draft(client, "proj_kb", 2))
    assert effective() == {a, b}
    from sqlalchemy.orm import Session

    from semantica_agent.core.envelope import utc_now
    from semantica_agent.modules.distillation.evolution_models import EvolutionCase

    with Session(client.app.state.engine) as db, db.begin():
        db.add(
            EvolutionCase(
                case_id="inherited",
                project_id="proj_kb",
                subject_key="inherited",
                active_proposal_id=a,
                state="COMMITTED",
                created_at=utc_now(),
                updated_at=utc_now(),
            )
        )
    payload = dict(outcome="VERIFIED_RESOLVED", release_id=current(client), basis="核实区域定义")
    verified = data(client.post(QUEUE + "/cases/inherited/verify", json=payload))
    assert verified["proposal_id"] == a
    file = first["files"][0]
    replacement = dict(
        file_path=file["file_path"],
        operation="update",
        yaml_content=file["yaml_content"].replace("门店区域1", "门店所属区域"),
    )
    c = publish(proposal(client, files=[replacement]))
    assert effective() == {b, c}
    data(client.post(_rollback_url(original), json=dict(expected_release_id=current(client))))
    assert effective() == set()


def test_rollback_pins_readers_rechecks_stores_and_keeps_newer_work(kb, monkeypatch):
    client, settings = kb
    _, old = _first_release(client, settings)
    confirm(client, settings, stage(client, "补充", filename="hotel.md"))
    job = submit(client)
    path = _rollback_url(old)
    assert (
        client.post(path, json=dict(expected_release_id=old)).json()["code"] == "BUILD_QUEUE_LOCKED"
    )
    execute(client, job)
    new = current(client)
    preview = client.get(path)
    assert preview.is_success, preview.text
    diff = preview.json()["data"]
    assert diff["target"]["vector_version"] == old
    assert diff["current"]["graph_version"] == new
    assert diff["target"]["a_version"] != diff["current"]["a_version"]
    assert diff["pending"]
    stage(client, "未发布", filename="draft.md")

    def switch(expected=new):
        return client.post(path, json=dict(expected_release_id=expected))

    assert switch(old).status_code == 409
    for side in ("read_graph", "read_vectors"):
        with monkeypatch.context() as patch:
            patch.setattr(IndexReader, side, lambda *_: [])
            assert switch().status_code == 409
            assert current(client) == new
    assert switch().is_success
    assert current(client) == old
    assert switch().status_code == 409
    assert (
        client.get(path.replace(old, new)).json()["data"]["target"]["a_version"]
        == diff["current"]["a_version"]
    )
    assert client.get(path.replace("proj_kb", "wrong")).status_code in (403, 404)


def test_first_release_acknowledges_pinned_delivery_after_equivalent_redelivery(warehouse):
    import json

    from native_adp_helpers import commit_adp, native_files, prepare
    from warehouse_build_helpers import _next

    from semantica_agent.modules.builds.events import drain, pending
    from semantica_agent.modules.jobs.models import BackgroundJob
    from semantica_agent.modules.warehouse.models import DtbPullBatch, DtbPullConfig

    client, _, factory, _ = warehouse
    url = URL.replace("proj_kb", "proj_dw")
    prepare(warehouse)
    commit_adp(client, native_files())
    job = submit(client, "full", url)
    with factory() as db:
        pinned = db.get(DtbPullConfig, "proj_dw").current_batch_id
        source = db.get(DtbPullBatch, pinned).build_job_id
        assert db.get(BackgroundJob, source).state == "pending_dispatch"
    latest = _next(warehouse)["b_version"]
    assert latest != pinned
    execute(client, job)
    with factory() as db:
        assert db.get(DtbPullConfig, "proj_dw").current_batch_id == latest
        event = db.get(BackgroundJob, source)
        assert event.state == "succeeded"
        assert json.loads(event.result_json) == {"merged_into": job}
        assert [e.job_id for e in pending(db, "proj_dw")] == [
            db.get(DtbPullBatch, latest).build_job_id
        ]
    drain(client.app.state.engine, client.app.state.settings)
    with factory() as db:
        assert not pending(db, "proj_dw")


def test_rollback_pauses_pending_and_preserves_pinned_releases(warehouse):
    from native_adp_helpers import commit_adp, native_files, prepare
    from warehouse_build_helpers import _next

    from semantica_agent.modules.builds.events import drain
    from semantica_agent.modules.builds.models import Build
    from semantica_agent.modules.builds.views import read_release
    from semantica_agent.modules.jobs.models import BackgroundJob
    from semantica_agent.modules.warehouse.models import DtbPullBatch

    client, gateway, factory, _ = warehouse
    state = client.app.state
    url = URL.replace("proj_kb", "proj_dw")
    prepare(warehouse)
    commit_adp(client, native_files())
    job = submit(client, "full", url)
    execute(client, job)
    old = current(client, url)
    with factory() as session:
        uid = session.get(BackgroundJob, job).user_id

    def read(version=None):
        return read_release(
            state.engine, state.settings, "proj_dw", user_id=uid, release_id=version
        )

    base = read()
    next(r for r in gateway.tables_rows if r["column_name"] == "paid_cny")["column_name"] = (
        "paid_new"
    )
    _next(warehouse)
    execute(client, submit(client, url=url))
    new = read()
    gateway.tables_rows[0]["table_comment"] = "新变更"
    pending_batch = _next(warehouse)["b_version"]
    path = _rollback_url(old, url)
    preview = client.get(path).json()["data"]
    assert set(preview) == {"current", "target", "dependencies", "pending"}
    assert preview["pending"] and preview["target"]["integrity"] == "verified"
    assert preview["target"]["mapping_sha256"] == base.manifest["mapping_sha256"]
    assert client.post(path, json=dict(expected_release_id=new.release_id)).is_success
    drain(state.engine, state.settings)
    assert not client.get(url).json()["data"]["active_job_id"]
    pinned = read(new.release_id)
    assert pinned.manifest["b_version"] == new.manifest["b_version"]
    restored = read()
    assert (
        restored.release_id == old and restored.manifest["b_version"] == base.manifest["b_version"]
    )
    latest = submit(client, url=url)
    with factory() as session:
        event_id = session.get(DtbPullBatch, pending_batch).build_job_id
        event = session.get(BackgroundJob, event_id)
        assert (event.state, event.error_code) == ("needs_reconcile", "ROLLBACK_PAUSED")
        assert session.get(Build, latest).base_release == old


def test_rollback_cannot_change_document_policy(kb):
    from test_zone_a_policy import API, change, preview

    client, settings = kb
    _, old = _first_release(client, settings)
    result = client.post(API, json=change(preview(client)))
    assert result.is_success, result.text
    execute(client, result.json()["data"]["job_id"])
    frozen = current(client)
    response = client.post(_rollback_url(old), json=dict(expected_release_id=frozen))
    assert response.status_code == 409 and response.json()["code"] == "ZONE_A_POLICY_CONFLICT"
    assert current(client) == frozen


def test_roll_forward_reuses_verified_release_and_records_each_switch(kb):
    from sqlalchemy import select

    from semantica_agent.db.engine import create_session_factory
    from semantica_agent.modules.builds.models import Rollback
    from semantica_agent.modules.iam.models import AuthAuditLog

    client, settings = kb
    old, new = _two_releases(client, settings)
    for src, dst in ((new, old), (old, new)):
        path = _rollback_url(dst)
        assert client.get(path).json()["data"]["pending"] == (dst == old)
        assert client.post(path, json=dict(expected_release_id=src)).is_success
        if dst == old:
            duplicate = client.post(URL, json=dict(mode="full", trigger_reason="恢复"))
            assert duplicate.json()["code"] == "RELEASE_ALREADY_BUILT"
    with create_session_factory(client.app.state.engine)() as session:
        history = session.scalars(select(Rollback).order_by(Rollback.created_at)).all()
        assert [(r.previous, r.target) for r in history] == [(new, old), (old, new)]
        audited = session.scalars(
            select(AuthAuditLog.reason_code).filter_by(action="build_rollback", outcome="success")
        )
        assert set(audited) == {r.rollback_id for r in history}


def test_rollback_requires_valid_credentials_on_both_endpoints(kb):
    from test_zone_c_git_commit import _seed_user_headers

    client, settings = kb
    _, old = _first_release(client, settings)
    path = _rollback_url(old)
    original = dict(client.headers)
    outsider = _seed_user_headers(
        settings, user_id="usr_view46", username="viewer46", role_id="user"
    )
    client.headers.clear()
    for headers in (
        {},
        {"Authorization": ""},
        {"Authorization": "Bearer null"},
        {"Authorization": "Basic test"},
        outsider,
    ):
        status = 403 if headers is outsider else 401
        assert client.get(path, headers=headers).status_code == status
        assert (
            client.post(path, json=dict(expected_release_id=old), headers=headers).status_code
            == status
        )
    client.headers.update(original)
    assert current(client) == old


@pytest.mark.parametrize("kind", ["graph", "vectors"])
def test_missing_historical_index_allows_clean_full_rebuild(kb, kind):
    from sqlalchemy import text

    from semantica_agent.db.engine import create_session_factory

    client, settings = kb
    old, new = _two_releases(client, settings)
    path = _rollback_url(old)
    assert client.post(path, json=dict(expected_release_id=new)).is_success
    with create_session_factory(client.app.state.engine).begin() as session:
        session.execute(
            text(
                "DELETE FROM fixture_indexes "
                "WHERE project_id=:pid AND kind=:kind AND version=:version"
            ),
            dict(pid="proj_kb", kind=kind, version=new),
        )
    assert client.get(path.replace(old, new)).status_code == 409
    rebuild = submit(client, "full")
    assert current(client) == old
    execute(client, rebuild)
    assert current(client) not in (old, new)
    assert submit(client, "full") == rebuild


def test_document_effective_version_tracks_release_not_latest_import(kb):
    from test_document_snapshots import ZONE

    client, settings = kb
    first = publish_version(client, settings)
    doc = ZONE + "/documents/" + first["doc_id"]
    tree = ZONE + "/tree"

    def check(synced, effective):
        (item,) = client.get(tree).json()["data"]["items"]
        detail = client.get(doc, params={"version_id": first["version_id"]}).json()["data"]
        for view in (item, detail):
            assert view["published_version_id"] == synced
            assert view["effective_version_id"] == effective

    v1 = first["version_id"]
    check(v1, None)
    execute(client, submit(client, "full"))
    old = current(client)
    check(v1, v1)
    second = stage(client, "新版")
    check(v1, v1)
    confirm(client, settings, second)
    v2 = second["version_id"]
    check(v2, v1)
    execute(client, submit(client))
    check(v2, v2)
    path = _rollback_url(old)
    assert client.post(path, json=dict(expected_release_id=current(client))).is_success
    check(v2, v1)
    flags = client.patch(doc + "/flags", json={"is_frozen": True})
    assert flags.json()["data"]["effective_version_id"] == v1
    for deprecated in (True, False):
        response = client.patch(doc + "/flags", json={"is_deprecated": deprecated})
        assert response.json()["data"]["effective_version_id"] is None
        check(v2, None)


def test_document_effective_version_is_project_local_and_damage_preserves_read_access(kb):
    from sqlalchemy import update
    from test_document_snapshots import ZONE

    from semantica_agent.modules.builds.models import Build

    client, settings = kb
    first, old = _first_release(client, settings)
    other = "proj_other"
    response = client.post(
        "/api/v1/projects",
        json=dict(id=other, name="另一项目", type="knowledge_only", initial_members=[]),
    )
    assert response.status_code == 201
    second = publish_version(client, settings, "其他口径", other)
    execute(client, submit(client, "full", URL.replace("proj_kb", other)))
    doc = ZONE + "/documents/" + first["doc_id"]
    assert client.get(doc).json()["data"]["effective_version_id"] == first["version_id"]
    with client.app.state.engine.begin() as conn:
        conn.execute(update(Build).where(Build.release_id == old).values(manifest="{}"))
    response = client.patch(doc + "/flags", json={"is_deprecated": True})
    assert response.status_code == 409 and response.json()["code"] == "BUILD_BASE_INVALID"
    detail = client.get(doc).json()["data"]
    assert not detail["is_deprecated"] and detail["effective_version_id"] is None
    (item,) = client.get(ZONE + "/tree").json()["data"]["items"]
    assert not item["is_deprecated"] and item["effective_version_id"] is None
    other_tree = ZONE.replace("proj_kb", other) + "/tree"
    (item,) = client.get(other_tree).json()["data"]["items"]
    assert item["effective_version_id"] == second["version_id"]
