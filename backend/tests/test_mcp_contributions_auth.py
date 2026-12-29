"""Explicit delegation for external MCP knowledge contributions."""

import json

import pytest
import sqlalchemy as sa
from alembic import command
from sqlalchemy.orm import Session
from test_document_snapshots import kb as kb

from semantica_agent.core.errors import AppError
from semantica_agent.db.migrate import build_alembic_config, get_expected_migration_head
from semantica_agent.modules.distillation.evolution_models import EvolutionGovernanceAudit
from semantica_agent.modules.iam.models import AuthAuditLog
from semantica_agent.modules.workspace.models import McpServiceAccount
from semantica_agent.modules.workspace.service_accounts import verify_mcp_service_account_token

PREVIOUS = "0069_evolution_governance_ext"
LATEST = "0073_fixed_review_policy"
HEAD = "0070_mcp_knowledge_contributions"
ACCOUNTS = "/api/v1/me/service-accounts"
POLICY = "/api/v1/distillation/proj_kb/governance/policy"
SA_FLAG = "allow_knowledge_contributions"
PROJECT_FLAG = "allow_mcp_knowledge_contributions"


def issue(client, suffix, **options):
    return client.post(
        ACCOUNTS,
        json=dict(project_id="proj_kb", name_suffix=suffix, scope="knowledge_read", **options),
    )


def test_sqlite_migration_replay_and_legacy_defaults(kb):
    client, settings = kb
    assert get_expected_migration_head() == LATEST
    engine = client.app.state.engine
    cfg = build_alembic_config(settings.database_url)
    legacy = issue(client, "legacy").json()["data"]
    assert client.put(POLICY, json={"daily_llm_call_budget": 18}).is_success
    fields = (("mcp_service_accounts", SA_FLAG), ("project_evolution_policies", PROJECT_FLAG))
    for _ in range(2):
        command.downgrade(cfg, PREVIOUS)
        for table, flag in fields:
            assert flag not in {c["name"] for c in sa.inspect(engine).get_columns(table)}
        command.upgrade(cfg, HEAD)
        for table, flag in fields:
            columns = {c["name"]: c for c in sa.inspect(engine).get_columns(table)}
            assert not columns[flag]["nullable"]
        # The current service-account projection also reads the independent upload opt-in.
        command.upgrade(cfg, LATEST)
        assert client.get(POLICY).json()["data"]["allow_interaction_upload"] is False
        assert client.get(ACCOUNTS).json()["data"]["items"][0]["allow_interaction_upload"] is False
        assert client.get(POLICY).json()["data"][PROJECT_FLAG] is False
        assert client.get(POLICY).json()["data"]["daily_llm_call_budget"] == 18
        with pytest.raises(AppError) as denied:
            verify_mcp_service_account_token(
                engine,
                project_id="proj_kb",
                bearer_token=legacy["client_secret"],
                require_knowledge_contributions=True,
            )
        assert (denied.value.status_code, denied.value.code) == (403, "MCP_CONTRIBUTIONS_DISABLED")
    assert client.put(POLICY, json={PROJECT_FLAG: True}).is_success
    command.stamp(cfg, PREVIOUS)
    command.upgrade(cfg, HEAD)
    assert client.get(POLICY).json()["data"][PROJECT_FLAG] is True


def test_sa_delegation_and_immediate_revocation(kb):
    client, _ = kb
    engine = client.app.state.engine
    for invalid in (0, 1, "true", "false", None):
        assert issue(client, "invalid", **{SA_FLAG: invalid}).status_code == 422
    default = issue(client, "default").json()["data"]
    granted = issue(client, "granted", **{SA_FLAG: True}).json()["data"]
    expected = {}
    for account, allowed in ((default, False), (granted, True)):
        item = account["service_account"]
        assert item[SA_FLAG] is allowed
        expected[item["sa_id"]] = allowed
        verified = verify_mcp_service_account_token(
            engine,
            project_id="proj_kb",
            bearer_token=account["client_secret"],
            require_knowledge_contributions=allowed,
        )
        assert verified.allow_knowledge_contributions is allowed
    items = client.get(ACCOUNTS).json()["data"]["items"]
    assert {item["sa_id"]: item[SA_FLAG] for item in items if item["sa_id"] in expected} == expected

    def verify(account, flag=True):
        return client.post(
            ACCOUNTS + "/verify",
            headers={"Authorization": f"Bearer {account['client_secret']}"},
            json={"project_id": "proj_kb", "require_knowledge_contributions": flag},
        )

    for invalid in (0, 1, "true", "false", None):
        assert verify(default, flag=invalid).status_code == 422

    default_id = default["service_account"]["sa_id"]
    with Session(engine) as db:
        before_last_used = db.get(McpServiceAccount, default_id).last_used_at
    denied = verify(default)
    assert denied.status_code == 403
    assert denied.json()["code"] == "MCP_CONTRIBUTIONS_DISABLED"
    with Session(engine) as db:
        assert db.get(McpServiceAccount, default_id).last_used_at == before_last_used
    assert verify(granted).json()["data"][SA_FLAG] is True
    granted_id = granted["service_account"]["sa_id"]
    with Session(engine) as db, db.begin():
        created = [
            a
            for a in db.scalars(sa.select(AuthAuditLog).filter_by(action="mcp_sa_created")).all()
            if a.target_id in expected
        ]
        assert {a.target_id for a in created} == expected.keys()
        for audit in created:
            assert f"{SA_FLAG}={str(expected[audit.target_id]).lower()}" in audit.reason_code
            assert default["client_secret"] not in (audit.reason_code or "")
            assert granted["client_secret"] not in (audit.reason_code or "")
        denial = db.scalars(
            sa.select(AuthAuditLog).filter_by(
                target_id=default_id,
                outcome="denied",
                reason_code="MCP_CONTRIBUTIONS_DISABLED",
            )
        ).one()
        assert denial.project_id == "proj_kb"
        assert default["client_secret"] not in (denial.reason_code or "")
        db.get(McpServiceAccount, granted_id).allow_knowledge_contributions = False
    assert verify(granted).json()["code"] == "MCP_CONTRIBUTIONS_DISABLED"
    assert client.delete(f"{ACCOUNTS}/{granted_id}").is_success
    assert verify(granted).json()["code"] == "MCP_SA_REVOKED"


def test_project_policy_versions_and_audit(kb):
    client, _ = kb
    initial = client.get(POLICY).json()["data"]
    assert initial[PROJECT_FLAG] is False
    for invalid in ("true", 1, 0, None):
        assert client.put(POLICY, json={PROJECT_FLAG: invalid}).status_code == 422
    version = initial["policy_version"]
    snapshots = []
    for body, enabled in (
        ({PROJECT_FLAG: True}, True),
        ({"daily_llm_call_budget": 42}, True),
        ({PROJECT_FLAG: False}, False),
    ):
        stored = client.put(POLICY, json=body).json()["data"]
        version += 1
        assert stored[PROJECT_FLAG] is enabled
        assert stored["policy_version"] == version
        assert client.get(POLICY).json()["data"] == stored
        snapshots.append(stored)
    with Session(client.app.state.engine) as db:
        audits = db.scalars(
            sa.select(EvolutionGovernanceAudit.details_json).filter_by(
                action="policy.update",
                project_id="proj_kb",
            )
        )
        assert sorted(map(json.loads, audits), key=lambda row: row["policy_version"]) == snapshots
