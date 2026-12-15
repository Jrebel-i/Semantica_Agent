"""Exercise chat through HTTP with the S03 model catalog and real project permissions."""

import pytest
from fastapi.testclient import TestClient
from test_agent_runners_and_probes import _seed_user, _setup_app
from test_personal_model_pool import CLAUDE, CODEX, GENERAL, KEY, SYNC, bind, choose, login, setup

from semantica_agent.app import create_app

API = "/api/v1/chat/sessions"
KB = {"project_id": "kb_gamma", "agent_runner": "pi", "model_id": GENERAL}


@pytest.fixture
def chat(migrated_settings_factory):
    app, settings, *_ = _setup_app(migrated_settings_factory)
    with TestClient(app, raise_server_exceptions=False) as client:
        setup(client)
        for pid, kind in (("kb_gamma", "knowledge_only"), ("dw_alpha", "warehouse")):
            resp = client.post("/api/v1/projects", json={"id": pid, "name": pid, "type": kind})
            assert resp.status_code == 201, resp.text
        bind(client)
        assert client.post(SYNC).status_code == 200
        yield client, settings


def data(response):
    assert response.status_code in (200, 201), response.text
    return response.json()["data"]


def test_recover_model_and_project_dialect_after_restart(chat):
    client, settings = chat
    payload = dict(KB, project_id="dw_alpha", dialect="Presto", title="转化率")
    created = data(client.post(API, json=payload))
    with TestClient(create_app(settings)) as reloaded:
        login(reloaded)
        item = data(reloaded.get(API + "/" + created["session_id"]))
        assert payload.items() <= item.items()
        assert item["lifecycle"] == "active"
        assert item["session_id"] == created["session_id"]


def test_knowledge_only_refuses_dialect_and_rechecks_current_model_pool(chat):
    client, _ = chat
    assert client.post(API, json=dict(KB, dialect="Doris")).status_code == 422
    assert client.post(API, json=dict(KB, model_id=CODEX, agent_runner="claude")).status_code == 422
    assert client.post(API, json=dict(KB, thinking_level="high")).status_code == 422
    data(choose(client, "pi", []))
    assert client.post(API, json=KB).status_code == 422
    data(choose(client, "pi", None))
    data(
        client.post(
            "/api/v1/admin/litellm/models/deepseek-v4.1-flash%23claude/probe",
            json={"explicit_authorized": True},
        )
    )
    saved = data(client.post(API, json=dict(KB, model_id=CLAUDE, thinking_level="high")))
    assert saved["thinking_level"] == "high" and saved["dialect"] is None
    assert client.delete(KEY).status_code == 200
    assert client.post(API, json=KB).status_code == 412
    assert data(client.get(API + "/" + saved["session_id"]))["model_id"] == CLAUDE


def test_search_paging_archive_restore_update_and_delete(chat):
    client, _ = chat

    def history(**params):
        return data(client.get(API, params={"project_id": "kb_gamma", **params}))

    assert history()["total"] == 0
    first = data(client.post(API, json=dict(KB, title="占比%")))
    second = data(client.post(API, json=dict(KB, title="占比")))
    data(client.post(API, json=dict(KB, project_id="dw_alpha")))
    assert history(search="%")["items"] == [first]
    assert history(page_size=1, page=2) == dict(
        items=[first], page=2, page_size=1, total_pages=2, total=2
    )
    path = API + "/" + first["session_id"]
    assert client.patch(path, json={"title": " "}).status_code == 422
    assert client.patch(path, json={"configuration": None}).status_code == 422
    assert (
        client.patch(
            path, json={"configuration": {"agent_runner": "pi", "model_id": "missing"}}
        ).status_code
        == 422
    )
    assert data(client.get(path)) == first
    config = {"agent_runner": "claude", "model_id": CLAUDE}
    assert data(client.patch(path, json={"configuration": config}))["model_id"] == CLAUDE
    assert data(client.patch(path, json={"title": "  名称  "}))["title"] == "名称"
    archived = data(client.patch(path, json={"lifecycle": "archived"}))
    assert history()["items"] == [second]
    assert history(lifecycle="archived")["items"] == [archived]
    assert client.patch(path, json={"configuration": config}).status_code == 409
    assert data(client.patch(path, json={"lifecycle": "active"}))["model_id"] == CLAUDE
    assert history(search="名称")["total"] == 1
    assert data(client.delete(path))["session_id"] == first["session_id"]
    assert client.get(path).status_code == 404
    assert history()["items"] == [second]


def test_project_scope_owner_permissions_and_archived_read_only(chat):
    client, settings = chat
    first = data(client.post(API, json=KB))
    path = API + "/" + first["session_id"]
    other = _seed_user(settings, user_id="usr_other", username="other", role_id="admin")
    denied = _seed_user(settings, user_id="usr_denied", username="denied", role_id="user")
    assert client.post(API, json=KB, headers=denied).status_code == 403
    params = {"project_id": "kb_gamma"}
    assert client.get(API, params=params, headers=denied).status_code == 403
    assert data(client.get(API, params=params, headers=other))["total"] == 0
    for method, body in (("GET", None), ("PATCH", {"title": "改写"}), ("DELETE", None)):
        assert client.request(method, path, json=body, headers=other).status_code == 404
        assert (
            client.request(method, path, json=body, params={"project_id": "dw_alpha"}).status_code
            == 404
        )
    data(client.patch("/api/v1/projects/kb_gamma", json={"status": "archived"}))
    assert client.post(API, json=KB).status_code == 409
    assert client.patch(path, json={"title": "改写"}).status_code == 409
    assert client.delete(path).status_code == 409
    assert data(client.get(path)) == first
    client.headers.clear()
    assert client.get(path).status_code == 401


def test_configuring_a_session_needs_only_one_database_connection(chat):
    from sqlalchemy import create_engine

    client, settings = chat
    original = client.app.state.engine
    limited = create_engine(settings.database_url, pool_size=1, max_overflow=0, pool_timeout=0.2)
    saved = data(client.post(API, json=KB))
    path = API + "/" + saved["session_id"]
    try:
        client.app.state.engine = limited
        create = client.post(API, json=KB)
        change = client.patch(
            path, json={"configuration": {"agent_runner": "claude", "model_id": CLAUDE}}
        )
        assert [create.status_code, change.status_code] == [201, 200]
    finally:
        client.app.state.engine = original
        limited.dispose()
    assert data(client.get(path))["model_id"] == CLAUDE


def test_every_chat_route_rejects_invalid_authentication_without_writing(chat):
    client, _ = chat
    saved = data(client.post(API, json=KB))
    path = API + "/" + saved["session_id"]
    history = API + "?project_id=kb_gamma"
    valid = client.headers.pop("Authorization")
    wrong_scheme = valid.replace("Bearer ", "Basic ", 1)
    routes = (
        ("GET", history, None),
        ("POST", API, KB),
        ("GET", path, None),
        ("PATCH", path, {"title": "未授权"}),
        ("PATCH", path, {"lifecycle": "archived"}),
        ("PATCH", path, {"configuration": {"agent_runner": "claude", "model_id": CLAUDE}}),
        ("DELETE", path, None),
    )
    for authorization in (None, "", "null", "Bearer ", "Bearer null", wrong_scheme):
        headers = {} if authorization is None else {"Authorization": authorization}
        for method, url, body in routes:
            result = client.request(method, url, headers=headers, json=body)
            assert result.status_code == 401, (method, url, result.status_code)
    client.headers["Authorization"] = valid
    assert data(client.get(path)) == saved
    assert data(client.get(history))["items"] == [saved]
    assert data(client.get(history + "&lifecycle=archived"))["total"] == 0
