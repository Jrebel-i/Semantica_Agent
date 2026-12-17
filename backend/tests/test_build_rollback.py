"""S07.3 exercises real versioned stores and current-pointer rollback."""

from test_build_incremental import URL, execute, submit
from test_document_snapshots import confirm, publish_version, stage
from test_document_snapshots import kb as kb
from test_zone_b_publication import warehouse as warehouse

from semantica_agent.modules.builds.indexes import IndexReader


def current(client, url=URL):
    return client.get(url).json()["data"]["current"]["release_id"]


def test_rollback_pins_readers_rechecks_stores_and_keeps_newer_work(kb, monkeypatch):
    client, settings = kb
    publish_version(client, settings)
    execute(client, submit(client, "full"))
    old = current(client)
    confirm(client, settings, stage(client, "补充", filename="hotel.md"))
    job = submit(client)
    path = URL.removesuffix("/jobs") + f"/snapshots/{old}/rollback"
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


def test_rollback_retains_newer_disables_and_pauses_pending(warehouse):
    from native_adp_helpers import commit_adp, native_files, prepare
    from test_build_diff import _next

    metric = "metric:air__gmv"

    from semantica_agent.modules.builds.events import drain
    from semantica_agent.modules.builds.views import read_release
    from semantica_agent.modules.jobs.models import BackgroundJob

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
    _next(warehouse)
    path = url.removesuffix("/jobs") + f"/snapshots/{old}/rollback"
    preview = client.get(path).json()["data"]
    assert metric in preview["disabled"] and metric in preview["dependencies"]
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
    assert not restored.manifest["evidence"][metric]["sql_eligible"]
    latest = submit(client, url=url)
    assert (
        client.get(url, params={"job_id": latest}).json()["data"]["report"]["base_release_id"]
        == old
    )


def test_roll_forward_reuses_verified_release_and_records_each_switch(kb):
    from sqlalchemy import select

    from semantica_agent.db.engine import create_session_factory
    from semantica_agent.modules.builds.models import Rollback

    client, settings = kb
    publish_version(client, settings)
    execute(client, submit(client, "full"))
    old = current(client)
    confirm(client, settings, stage(client, "补充", filename="hotel.md"))
    execute(client, submit(client))
    new = current(client)
    for src, dst in ((new, old), (old, new)):
        path = URL.removesuffix("/jobs") + f"/snapshots/{dst}/rollback"
        assert client.get(path).json()["data"]["pending"] == (dst == old)
        assert client.post(path, json=dict(expected_release_id=src)).is_success
        if dst == old:
            duplicate = client.post(URL, json=dict(mode="full", trigger_reason="恢复"))
            assert duplicate.json()["code"] == "RELEASE_ALREADY_BUILT"
    with create_session_factory(client.app.state.engine)() as session:
        history = session.scalars(select(Rollback).order_by(Rollback.created_at))
        assert [(r.previous, r.target) for r in history] == [(new, old), (old, new)]


def test_rollback_requires_valid_credentials_on_both_endpoints(kb):
    from test_zone_c_git_commit import _seed_user_headers

    client, settings = kb
    publish_version(client, settings)
    execute(client, submit(client, "full"))
    old = current(client)
    path = URL.removesuffix("/jobs") + f"/snapshots/{old}/rollback"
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


def test_missing_historical_index_allows_clean_full_rebuild(kb):
    from sqlalchemy import text

    from semantica_agent.db.engine import create_session_factory

    client, settings = kb
    publish_version(client, settings)
    execute(client, submit(client, "full"))
    old = current(client)
    confirm(client, settings, stage(client, "补充", filename="hotel.md"))
    execute(client, submit(client))
    new = current(client)
    path = URL.removesuffix("/jobs") + f"/snapshots/{old}/rollback"
    assert client.post(path, json=dict(expected_release_id=new)).is_success
    with create_session_factory(client.app.state.engine).begin() as session:
        session.execute(
            text(
                "DELETE FROM fixture_indexes "
                "WHERE project_id=:pid AND kind=:kind AND version=:version"
            ),
            dict(pid="proj_kb", kind="graph", version=new),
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
    path = URL.removesuffix("/jobs") + f"/snapshots/{old}/rollback"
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
    first = publish_version(client, settings)
    execute(client, submit(client, "full"))
    old = current(client)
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
