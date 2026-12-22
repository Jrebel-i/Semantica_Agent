import re
from secrets import token_hex

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event
from test_operations_admin import _seed_user

from semantica_agent.app import create_app
from semantica_agent.core.errors import AppError
from semantica_agent.modules.distillation.semantic_batches import platform
from semantica_agent.modules.operations.model_policy import resolve_model_policy
from semantica_agent.request_budget import ModelBudget


@pytest.fixture
def policy_config(migrated_settings_factory):
    settings, _ = migrated_settings_factory()
    budget = ModelBudget(
        window=30000, margin=500, output=12000, synthesis_output=9000, audit_output=1500
    )
    settings.platform_model_budgets = dict(primary=budget, first=budget, second=budget)
    admin = _seed_user(settings, user_id="ops", username="ops", role_id="admin")
    secret = token_hex(24)
    with TestClient(create_app(settings), headers=admin) as client:

        def save(**changes):
            response = client.put("/api/v1/admin/platform-sk", json=changes)
            assert response.status_code == 200 and secret not in response.text
            return response.json()["data"]

        data = save(default_distill_model="primary", api_key=secret)
        assert data["model_budgets"][0]["audit_input_limit"] == 28000
        assert data["model_budgets"][0]["audit_output_reserve"] == 1500
        assert not data["verification_policy"]["semantic_v2_ready"]
        yield client.app.state.engine, settings, save, secret


def test_policy_quorum_digest_and_windows(policy_config):
    engine, settings, save, secret = policy_config
    legacy = resolve_model_policy(engine, settings)
    assert legacy.protocol_version == "legacy" and legacy.verifiers[0].model == "primary"
    assert not legacy.primary.window.configured_synthesis and legacy.primary.window.configured_audit
    settings.stage2_verification_protocol = "semantic_v2"
    with pytest.raises(AppError) as err:
        resolve_model_policy(engine, settings, stage2=True)
    assert (err.value.status_code, err.value.code) == (412, "MODEL_POLICY_INVALID")
    for count, second in enumerate(["", "second"], start=1):
        summary = save(default_verify_model="first", secondary_verify_model=second)[
            "verification_policy"
        ]
        policy = resolve_model_policy(engine, settings, stage2=True)
        assert summary["semantic_v2_ready"]
        assert policy.quorum == len(policy.verifiers) == count
        assert [v.model for v in policy.verifiers] == summary["verifier_models"]
        assert policy.primary.window.configured_synthesis
        assert policy.key == secret and secret not in repr(policy)
        assert re.fullmatch("[0-9a-f]{64}", policy.policy_digest)
        assert policy.policy_digest == summary["policy_digest"]
        assert resolve_model_policy(engine, settings, stage2=True) == policy
    settings.platform_model_budgets["second"] = ModelBudget(
        window=10000, margin=1000, output=10000, audit_output=9000
    )
    for _ in range(2):
        with pytest.raises(AppError) as err:
            resolve_model_policy(engine, settings, stage2=True)
        assert (err.value.status_code, err.value.code) == (412, "MODEL_WINDOW_UNKNOWN")
        settings.platform_model_budgets.pop("second", None)


def test_stage_two_reads_one_platform_snapshot(policy_config):
    engine, settings, save, _ = policy_config
    data = save(default_verify_model="first")
    reads = []

    def track(conn, cursor, statement, parameters, context, executemany):
        if "FROM platform_model_configs" in statement:
            reads.append(statement)

    event.listen(engine, "before_cursor_execute", track)
    try:
        primary, verifier = platform(engine, settings)
    finally:
        event.remove(engine, "before_cursor_execute", track)
    assert len(reads) == 1
    assert primary.version == verifier.version == data["version"]
    assert (primary.model, verifier.model) == ("primary", "first")
