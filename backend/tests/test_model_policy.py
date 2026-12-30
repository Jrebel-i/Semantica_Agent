import re
from secrets import token_hex

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event
from test_operations_admin import _seed_user

from semantica_agent.app import create_app
from semantica_agent.config import Settings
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


def test_default_migration_protocol_requires_two_independent_votes(policy_config):
    engine, settings, save, _ = policy_config
    defaults = Settings(_env_file=None)
    assert (
        defaults.stage1_verification_protocol
        == defaults.stage2_verification_protocol
        == "semantic_v2"
    )
    settings.stage1_verification_protocol = settings.stage2_verification_protocol = "semantic_v2"
    summary = save(default_verify_model="first")["verification_policy"]
    assert not summary["semantic_v2_ready"] and summary["quorum_required"] == 2
    for stage2 in (False, True):
        with pytest.raises(AppError) as err:
            resolve_model_policy(engine, settings, stage2=stage2)
        assert err.value.code == "MODEL_POLICY_INVALID"


@pytest.mark.parametrize("stage2", [False, True])
def test_duplicate_models_rejected_before_dispatch(policy_config, stage2):
    from sqlalchemy.orm import Session

    from semantica_agent.modules.operations.models import PlatformModelConfig

    engine, settings, _, _ = policy_config
    settings.stage1_verification_protocol = settings.stage2_verification_protocol = "semantic_v2"
    with Session(engine) as db, db.begin():
        cfg = db.get(PlatformModelConfig, "default")
        cfg.default_verify_model = cfg.secondary_verify_model = "first"
    with pytest.raises(AppError) as err:
        resolve_model_policy(engine, settings, stage2=stage2)
    assert err.value.code == "MODEL_POLICY_INVALID"


def test_no_implicit_legacy_synthesis(policy_config):
    from semantica_agent.modules.distillation.evidence_ledger import require_new_verification_policy

    _, settings, _, _ = policy_config
    require_new_verification_policy(settings)
    for config in (
        None,
        settings.model_copy(update={"app_env": "development"}),
        settings.model_copy(update={"stage2_verification_protocol": "legacy"}),
    ):
        with pytest.raises(AppError) as err:
            require_new_verification_policy(config)
        assert err.value.code == "MODEL_POLICY_INVALID"


def test_policy_quorum_digest_and_windows(policy_config):
    engine, settings, save, secret = policy_config
    with pytest.raises(AppError) as err:
        resolve_model_policy(engine, settings)
    assert err.value.code == "MODEL_POLICY_INVALID"
    data0 = save(default_distill_model="primary")
    assert data0["verification_policy"]["independent_verifier_count"] == 0
    assert data0["verification_policy"]["quorum_required"] == 2
    settings.stage2_verification_protocol = "semantic_v2"
    with pytest.raises(AppError) as err:
        resolve_model_policy(engine, settings, stage2=True)
    assert (err.value.status_code, err.value.code) == (412, "MODEL_POLICY_INVALID")
    with pytest.raises(AppError) as err:
        platform(engine, settings)
    assert (err.value.status_code, err.value.code) == (412, "MODEL_POLICY_INVALID")
    for count, second in enumerate(["", "second"], start=1):
        summary = save(default_verify_model="first", secondary_verify_model=second)[
            "verification_policy"
        ]
        if not second:
            assert not summary["semantic_v2_ready"]
            continue
        policy = resolve_model_policy(engine, settings, stage2=True)
        assert summary["semantic_v2_ready"]
        assert summary["quorum_required"] == count
        assert policy.quorum == len(policy.verifiers) == count
        assert [v.model for v in policy.verifiers] == summary["verifier_models"]
        assert policy.primary.window.configured_synthesis
        assert policy.key == secret and secret not in repr(policy)
        assert re.fullmatch("[0-9a-f]{64}", policy.policy_digest)
        assert policy.policy_digest == summary["policy_digest"]
        assert resolve_model_policy(engine, settings, stage2=True) == policy
    baseline_digest = resolve_model_policy(engine, settings, stage2=True).policy_digest
    thinking_settings = settings.model_copy(update={"zone_a_disable_thinking_models": {"first"}})
    assert (
        resolve_model_policy(engine, thinking_settings, stage2=True).policy_digest
        != baseline_digest
    )
    settings.platform_model_budgets["second"] = ModelBudget(
        window=10000, margin=1000, output=10000, audit_output=9000
    )
    for _ in range(2):
        with pytest.raises(AppError) as err:
            resolve_model_policy(engine, settings, stage2=True)
        assert (err.value.status_code, err.value.code) == (412, "MODEL_WINDOW_UNKNOWN")
        settings.platform_model_budgets.pop("second", None)
    settings.stage2_verification_protocol = "legacy"
    settings.platform_model_budgets["first"] = ModelBudget(
        window=30000,
        margin=500,
        output=12000,
        synthesis_output=9000,
        synthesis_response_bytes=100_000,
        audit_output=1500,
        audit_response_bytes=10_000,
    )
    legacy_with_v2 = resolve_model_policy(engine, settings, stage2=True)
    assert [v.model for v in legacy_with_v2.verifiers] == ["first"]
    assert legacy_with_v2.verifiers[0].wire_limit == 200_000
    primary_p, verifier_p = platform(engine, settings)
    assert (primary_p.model, verifier_p.model) == ("primary", "first")
    assert verifier_p.wire_limit == 200_000
    stage1_only_fail = settings.model_copy(
        update={
            "platform_model_budgets": {
                **settings.platform_model_budgets,
                "primary": ModelBudget(window=8500, margin=500, output=8000, synthesis_output=1000),
            }
        }
    )
    from semantica_agent.db.engine import create_session_factory
    from semantica_agent.modules.operations.model_policy import read_policy_snapshot

    with create_session_factory(engine)() as db:
        snap = read_policy_snapshot(db, stage1_only_fail)
        assert not snap.semantic_v2_ready
        assert all("primary" not in item and "second" not in item for item in snap.blockers)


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
