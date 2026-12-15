"""Exercise the S03 model pool through authenticated HTTP and real S13 registry rows."""

from secrets import token_urlsafe

import pytest
from fastapi.testclient import TestClient
from test_agent_runners_and_probes import (
    DIGEST_PI_V1,
    PERSONAL_LITELLM_SECRET,
    PLAT_LITELLM_SECRET,
    _seed_user,
    _setup_app,
)

from semantica_agent.app import create_app

POOL = "/api/v1/me/agent-model-bindings"
SYNC = "/api/v1/me/litellm/sync-models"
KEY = "/api/v1/me/credentials/litellm-sk"
RUNNERS = "/api/v1/admin/agent-runners"
CLAUDE = "deepseek-v4.1-flash#claude"
CODEX = "gpt-5-codex#codex"
GENERAL = "qwen3-coder-plus"


class PersonalGateway:
    def __init__(self):
        self.ids = [CLAUDE, CODEX, GENERAL]
        self.keys = []
        self.fail = False
        self.on_call = None

    def list_models(self, *, api_key, base_url):
        from semantica_agent.modules.workspace.model_gateway import (
            ModelGatewayError,
            model_protocols,
        )

        self.keys.append(api_key)
        result = {key: model_protocols(key) for key in self.ids}
        if self.on_call:
            hook, self.on_call = self.on_call, None
            hook()
        if self.fail:
            raise ModelGatewayError("rejected " + api_key)
        return result


def login(client):
    response = client.post(
        "/api/v1/auth/admin/login",
        json={"username": "ops-admin", "password": "ValidAdminPass!2026"},
    )
    client.headers.update({"Authorization": "Bearer " + response.json()["data"]["access_token"]})


def setup(client):
    login(client)
    client.app.state.personal_model_gateway = PersonalGateway()
    assert client.get(RUNNERS).status_code == 200
    for agent in ("pi", "claude", "codex"):
        if agent != "pi":
            res = client.patch(RUNNERS + "/" + agent, json=dict(enabled=True, expected_version=1))
            assert res.status_code == 200, res.text
        digest = {
            "pi": DIGEST_PI_V1,
            "claude": "sha256:" + "1" * 64,
            "codex": "sha256:" + "2" * 64,
        }[agent]
        r = client.post(RUNNERS + "/" + agent + "/verify", json={"candidate_image_digest": digest})
        assert r.status_code == 200 and r.json()["data"]["runner"]["selectable"], r.text
    return client.app.state.personal_model_gateway


@pytest.fixture
def pool(migrated_settings_factory):
    app, settings, *_ = _setup_app(migrated_settings_factory)
    with TestClient(app) as client:
        gateway = setup(client)
        yield client, settings, gateway


def bind(client, key=PERSONAL_LITELLM_SECRET):
    result = client.put(KEY, json={"api_key": key})
    assert result.status_code == 200, result.text


def runners(response):
    assert response.status_code == 200, response.text
    return {a["agent_id"]: a for a in response.json()["data"]["runners"]}


def choose(client, agent, ids):
    return client.put(POOL, json={"agent_id": agent, "model_ids": ids})


def test_three_modes_survive_reload_and_dynamic_admin_defaults(pool):
    client, settings, gateway = pool
    bind(client)
    initial = runners(client.post(SYNC))
    assert initial["pi"]["mode"] == "inherit" and initial["pi"]["model_ids"] is None
    assert set(initial["pi"]["selected_model_ids"]) == {CLAUDE, GENERAL}
    assert {m["model_id"] for m in initial["claude"]["models"]} == {CLAUDE, GENERAL}
    assert {m["model_id"] for m in initial["codex"]["models"]} == {CODEX, GENERAL}
    assert choose(client, "claude", [CODEX]).status_code == 422
    assert choose(client, "pi", ["not-authorized"]).status_code == 422
    assert choose(client, "pi", [CODEX, CODEX]).status_code == 422
    assert client.put(POOL, json={"agent_id": "pi"}).status_code == 422
    assert runners(choose(client, "pi", []))["pi"]["mode"] == "empty"
    assert runners(choose(client, "claude", [GENERAL]))["claude"]["mode"] == "custom"
    with TestClient(create_app(settings)) as reloaded:
        login(reloaded)
        saved = runners(reloaded.get(POOL))
        assert saved["pi"]["model_ids"] == saved["pi"]["selected_model_ids"] == []
        assert saved["claude"]["selected_model_ids"] == [GENERAL]
        assert saved["codex"] == initial["codex"]
    version = next(
        r["version"] for r in client.get(RUNNERS).json()["data"]["items"] if r["agent_id"] == "pi"
    )
    update = client.patch(
        RUNNERS + "/pi", json=dict(expected_version=version, default_models=[CODEX])
    )
    assert update.status_code == 200, update.text
    assert runners(client.get(POOL))["pi"]["selected_model_ids"] == []
    restored = runners(choose(client, "pi", None))
    assert restored["pi"]["selected_model_ids"] == [CODEX] and restored["pi"]["mode"] == "inherit"
    assert restored["claude"]["selected_model_ids"] == [GENERAL]


def test_uses_only_caller_key_and_preserves_last_success_on_failure(pool):
    client, settings, gateway = pool
    r = client.put(
        "/api/v1/admin/platform-sk",
        json=dict(
            base_url=settings.default_litellm_base_url,
            api_key=PLAT_LITELLM_SECRET,
            secret_action="replace",
            default_distill_model="qwen-plus",
            expected_version=1,
        ),
    )
    assert r.status_code == 200, r.text
    assert client.post(SYNC).status_code == 412 and not gateway.keys
    bind(client)
    assert client.post(SYNC).status_code == 200
    before = runners(choose(client, "pi", [CLAUDE]))
    gateway.fail = True
    error = client.post(SYNC)
    assert error.status_code == 502 and PERSONAL_LITELLM_SECRET not in error.text
    retained = client.get(POOL)
    assert retained.json()["data"]["sync_error"] and runners(retained) == before
    assert PERSONAL_LITELLM_SECRET not in retained.text
    assert gateway.keys == [PERSONAL_LITELLM_SECRET] * 2
    viewer = _seed_user(settings, user_id="usr_other", username="viewer", role_id="user")
    other = client.get(POOL, headers=viewer)
    assert not other.json()["data"]["bound"] and not runners(other)["pi"]["models"]
    assert runners(other)["pi"]["mode"] == "inherit"
    gateway.fail = False
    gateway.ids = [GENERAL]
    refreshed = runners(client.post(SYNC))
    assert refreshed["pi"]["model_ids"] == [CLAUDE] and refreshed["pi"]["selected_model_ids"] == []
    assert not client.get(POOL).json()["data"]["sync_error"]
    assert client.delete(KEY).status_code == 200
    assert not runners(client.get(POOL))["pi"]["models"]
    client.headers.clear()
    assert client.get(POOL).status_code == 401


def test_new_sync_and_rebinding_supersede_inflight_responses(pool):
    client, settings, gateway = pool
    bind(client)

    def resync():
        gateway.ids = [GENERAL]
        assert client.post(SYNC).status_code == 200

    gateway.on_call = resync
    assert client.post(SYNC).status_code == 409
    assert [m["model_id"] for m in runners(client.get(POOL))["pi"]["models"]] == [GENERAL]
    gateway.on_call = lambda: bind(client, token_urlsafe(32))
    assert client.post(SYNC).status_code == 409
    assert not runners(client.get(POOL))["pi"]["models"]
    assert choose(client, "pi", [GENERAL]).status_code == 422


def test_fresh_capability_only_and_disabled_runner_is_removed(pool):
    client, settings, gateway = pool
    bind(client)
    initial = runners(client.post(SYNC))
    assert not any(m["vision_supported"] or m["thinking_levels"] for m in initial["pi"]["models"])
    probe = client.post(
        "/api/v1/admin/litellm/models/deepseek-v4.1-flash%23claude/probe",
        json={"explicit_authorized": True},
    )
    assert probe.status_code == 200, probe.text
    by_id = {m["model_id"]: m for m in runners(client.get(POOL))["pi"]["models"]}
    assert by_id[CLAUDE]["vision_supported"] and "high" in by_id[CLAUDE]["thinking_levels"]
    assert not by_id[GENERAL]["vision_supported"] and not by_id[GENERAL]["thinking_levels"]
    version = next(
        r["version"] for r in client.get(RUNNERS).json()["data"]["items"] if r["agent_id"] == "pi"
    )
    assert (
        client.patch(
            RUNNERS + "/pi", json=dict(expected_version=version, enabled=False)
        ).status_code
        == 200
    )
    assert "pi" not in runners(client.get(POOL))
    assert choose(client, "pi", [CLAUDE]).status_code == 422


def test_partial_capabilities_do_not_enable_unverified_features(pool):
    from semantica_agent.modules.operations.probing import ModelProbeResult

    client, settings, _ = pool
    bind(client)
    assert client.post(SYNC).status_code == 200
    client.app.state.model_capability_prober.next_result = ModelProbeResult(
        vision_status="supported",
        thinking_status="unknown",
        thinking_levels=[],
        probe_status="partial",
        latency_ms=1,
        diagnostic="unavailable",
    )
    response = client.post(
        "/api/v1/admin/litellm/models/qwen3-coder-plus/probe", json={"explicit_authorized": True}
    )
    assert response.status_code == 200, response.text

    def current():
        return next(
            m for m in runners(client.get(POOL))["pi"]["models"] if m["model_id"] == GENERAL
        )

    assert current() == dict(model_id=GENERAL, vision_supported=True, thinking_levels=[])
    update = client.put(
        "/api/v1/admin/platform-sk",
        json=dict(
            base_url=settings.default_litellm_base_url,
            api_key=PLAT_LITELLM_SECRET,
            secret_action="replace",
            default_distill_model=GENERAL,
            expected_version=1,
        ),
    )
    assert update.status_code == 200, update.text
    assert not current()["vision_supported"]


def test_two_bound_users_do_not_share_models_or_preferences(pool):
    client, settings, gateway = pool
    bind(client)
    assert client.post(SYNC).status_code == 200
    before = runners(choose(client, "pi", [CODEX]))
    other = _seed_user(settings, user_id="usr_second", username="second", role_id="user")
    second_key = token_urlsafe(32)
    assert client.put(KEY, headers=other, json={"api_key": second_key}).status_code == 200
    gateway.ids = [GENERAL]
    pool2 = runners(client.post(SYNC, headers=other))
    assert gateway.keys == [PERSONAL_LITELLM_SECRET, second_key]
    assert pool2["pi"]["selected_model_ids"] == [GENERAL]
    assert (
        client.put(POOL, headers=other, json=dict(agent_id="pi", model_ids=[CODEX])).status_code
        == 422
    )
    assert (
        client.put(POOL, headers=other, json=dict(agent_id="pi", model_ids=[])).status_code == 200
    )
    assert runners(client.get(POOL)) == before
    assert runners(client.get(POOL, headers=other))["pi"]["mode"] == "empty"
    assert client.delete(KEY, headers=other).status_code == 200
    assert client.post(SYNC, headers=other).status_code == 412
    assert runners(client.get(POOL)) == before


def test_edit_keeps_previously_saved_unavailable_models_without_granting_access(pool):
    client, _, gateway = pool
    bind(client)
    assert client.post(SYNC).status_code == 200
    assert choose(client, "pi", [CLAUDE, GENERAL]).status_code == 200
    gateway.ids = [GENERAL]
    assert client.post(SYNC).status_code == 200
    assert choose(client, "pi", [CLAUDE, CODEX]).status_code == 422
    pi = runners(choose(client, "pi", [CLAUDE]))["pi"]
    assert pi["model_ids"] == [CLAUDE] and pi["selected_model_ids"] == []
    gateway.ids.append(CLAUDE)
    assert runners(client.post(SYNC))["pi"]["selected_model_ids"] == [CLAUDE]


def test_all_model_routes_require_personal_workspace(pool):
    from semantica_agent.db.engine import create_session_factory
    from semantica_agent.modules.iam.models import IamRole

    client, settings, gateway = pool
    restricted = _seed_user(settings, user_id="usr_denied", username="denied", role_id="user")
    with create_session_factory(client.app.state.engine).begin() as session:
        session.get(IamRole, "user").permissions_json = "[]"
    client.headers.clear()
    for headers, status in [
        ({}, 401),
        ({"Authorization": "Basic invalid"}, 401),
        (restricted, 403),
    ]:
        assert client.get(POOL, headers=headers).status_code == status
        assert client.post(SYNC, headers=headers).status_code == status
        response = client.put(POOL, headers=headers, json={"agent_id": "pi", "model_ids": []})
        assert response.status_code == status
    assert not gateway.keys
