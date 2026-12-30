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


def test_budget_structured_output_mode_wires_profile_and_preserves_default_hashes(policy_config):
    import json

    from semantica_agent.modules.distillation import semantic_verify
    from semantica_agent.modules.distillation.semantic_wire import Stage2ExtractWireV3
    from semantica_agent.modules.documents import batches, semantic_migration

    # Pre-PR SHA-256 baselines for omitted and explicit None across base/synthesis/audit/omit_temp.
    baselines = [
        (
            dict(window=128000, output=8000, margin=2000),
            "dab53148d1195335eef7f84eb3a347c6001176d9db8c2b5a3680464dd3fe5d97",
        ),
        (
            dict(window=128000, output=8000, margin=2000, omit_temperature=True),
            "3b582da5f8ba08bb2c8ecb14044d460002f45420c844d4eda13386eb382043a2",
        ),
        (
            dict(window=128000, output=8000, margin=2000, synthesis_output=4000),
            "68e30a5c7eb614aede049f015d462b68c6614134a0ef65dff6980cf9cad75c55",
        ),
        (
            dict(
                window=128000,
                output=8000,
                margin=2000,
                synthesis_output=4000,
                audit_output=4000,
            ),
            "a0ab23c9d45b89d3281ee2986aa07789ba2ca6d11a448c5c76bc2c39a4cfe4d4",
        ),
        (
            dict(
                window=128000,
                output=8000,
                margin=2000,
                synthesis_output=4000,
                audit_output=4000,
                omit_temperature=True,
            ),
            "7df979657bd04fe3c25b73080df6b40400270fa5a6463638ecf9cde91919b875",
        ),
    ]
    for kwargs, expected_hash in baselines:
        omitted = ModelBudget(**kwargs)
        explicit_none = ModelBudget(**kwargs, structured_output_mode=None)
        assert omitted.version == expected_hash
        assert explicit_none.version == expected_hash
        assert "structured_output_mode" not in omitted.model_dump()
        assert "structured_output_mode" not in explicit_none.model_dump()
        assert ModelBudget(**kwargs, structured_output_mode="json_schema").version != expected_hash

    engine, settings, save, _ = policy_config
    settings = settings.model_copy(
        update={
            "stage1_verification_protocol": "semantic_v2",
            "stage2_verification_protocol": "semantic_v2",
        }
    )
    save(default_verify_model="first", secondary_verify_model="second")
    base_policy = resolve_model_policy(engine, settings, stage2=True)
    base_legacy_stage2 = resolve_model_policy(
        engine, settings, stage2=True, protocol_version="legacy"
    )
    assert base_policy.primary.structured_output_profile is None
    assert all(v.structured_output_profile is None for v in base_policy.verifiers)

    configured = settings.model_copy(
        update={
            "platform_model_budgets": {
                **settings.platform_model_budgets,
                "primary": settings.platform_model_budgets["primary"].model_copy(
                    update={"structured_output_mode": "json_schema"}
                ),
                "first": settings.platform_model_budgets["first"].model_copy(
                    update={"structured_output_mode": "forced_tool"}
                ),
                "second": settings.platform_model_budgets["second"].model_copy(
                    update={"structured_output_mode": "json_object"}
                ),
            }
        }
    )
    policy = resolve_model_policy(engine, configured, stage2=True)
    assert policy.policy_digest != base_policy.policy_digest
    assert policy.primary.structured_output_profile is not None
    assert policy.primary.structured_output_profile.preferred_mode == "json_schema"
    assert policy.primary.structured_output_profile.fallback_mode == "json_object"
    assert policy.verifiers[0].structured_output_profile is not None
    assert policy.verifiers[0].structured_output_profile.preferred_mode == "forced_tool"
    assert policy.verifiers[0].structured_output_profile.fallback_mode == "json_object"
    assert policy.verifiers[0].structured_output_profile.tool_name == "emit_semantic"
    assert policy.verifiers[1].structured_output_profile is not None
    assert policy.verifiers[1].structured_output_profile.preferred_mode == "json_object"
    assert policy.verifiers[1].structured_output_profile.fallback_mode == "prompt"

    prompt_only = settings.model_copy(
        update={
            "platform_model_budgets": {
                **settings.platform_model_budgets,
                "primary": settings.platform_model_budgets["primary"].model_copy(
                    update={"structured_output_mode": "prompt", "omit_temperature": True}
                ),
            }
        }
    )
    prompt_policy = resolve_model_policy(engine, prompt_only, stage2=True)
    assert prompt_policy.primary.structured_output_profile is not None
    assert prompt_policy.primary.structured_output_profile.preferred_mode == "prompt"
    assert prompt_policy.primary.structured_output_profile.fallback_mode is None

    # Legacy protocol must not attach structured_output_profile or change legacy digests.
    legacy_policy = resolve_model_policy(
        engine, configured, stage2=True, protocol_version="legacy"
    )
    assert legacy_policy.primary.structured_output_profile is None
    assert all(v.structured_output_profile is None for v in legacy_policy.verifiers)
    assert legacy_policy.primary.window.version == base_legacy_stage2.primary.window.version
    assert (
        legacy_policy.verifiers[0].window.version == base_legacy_stage2.verifiers[0].window.version
    )
    assert legacy_policy.primary.window.structured_output_mode is None
    legacy_both_base = resolve_model_policy(
        engine,
        settings.model_copy(
            update={
                "stage1_verification_protocol": "legacy",
                "stage2_verification_protocol": "legacy",
            }
        ),
        stage2=True,
    )
    legacy_both_configured = resolve_model_policy(
        engine,
        configured.model_copy(
            update={
                "stage1_verification_protocol": "legacy",
                "stage2_verification_protocol": "legacy",
            }
        ),
        stage2=True,
    )
    assert legacy_both_configured.policy_digest == legacy_both_base.policy_digest

    # Legacy Stage 1 plan digest must remain unchanged when structured_output_mode is enabled.
    legacy_source = {"doc_path": "a.md", "anchor_rule": batches.SOURCE_RULE}
    base_models = [
        batches.Model("primary", settings.platform_model_budgets["primary"]),
        batches.Model("first", settings.platform_model_budgets["first"]),
    ]
    configured_models = [
        batches.Model("primary", configured.platform_model_budgets["primary"]),
        batches.Model("first", configured.platform_model_budgets["first"]),
    ]
    base_plan_digest = batches.plan_digest(
        legacy_source, "md", "h1", "https://gateway.example", base_models, []
    )
    assert (
        batches.plan_digest(
            legacy_source,
            "md",
            "h1",
            "https://gateway.example",
            configured_models,
            [],
            frozen_digest=base_plan_digest,
        )
        == base_plan_digest
    )

    # Stage 1 and Stage 2 requests serialize strict json_schema when configured.
    stage1_policy = resolve_model_policy(engine, configured, stage2=False)
    params, _, check = semantic_migration._request(
        stage1_policy.primary, "extract", {"sources": []}
    )
    check()
    stage1_body = json.loads(params["prepared"].body_bytes)
    assert stage1_body["response_format"]["type"] == "json_schema"
    assert stage1_body["response_format"]["json_schema"]["strict"] is True

    stage2_body = json.loads(
        semantic_verify.request(
            policy.primary,
            semantic_verify._EXTRACT,
            {"target": "测试", "sources": []},
            Stage2ExtractWireV3,
        )
    )
    assert stage2_body["response_format"]["type"] == "json_schema"
    assert stage2_body["response_format"]["json_schema"]["strict"] is True
