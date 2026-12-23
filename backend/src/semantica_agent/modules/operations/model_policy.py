"""Resolve platform model slots and credentials from one configuration snapshot."""

import json
from dataclasses import dataclass, field
from hashlib import sha256
from typing import Literal

from pydantic import BaseModel
from sqlalchemy import Engine, select, text
from sqlalchemy.orm import Session

from semantica_agent.config import Settings
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.credentials.models import Credential
from semantica_agent.modules.credentials.usecases import (
    PURPOSE_PLATFORM_LLM_SK,
    _validate_approved_gateway,
    resolve_credential_secret,
)
from semantica_agent.request_budget import ModelBudget

from .models import PlatformModelConfig

Protocol = Literal["legacy", "semantic_v2"]
Role = Literal["primary", "verifier_1", "verifier_2"]


@dataclass(frozen=True)
class ModelSpec:
    role: Role
    model: str
    window: ModelBudget
    disable_thinking: bool
    wire_limit: int


class VerificationPolicyData(BaseModel):
    stage1_protocol: Protocol
    stage2_protocol: Protocol
    primary_model: str
    verifier_models: list[str]
    independent_verifier_count: int
    quorum_required: int
    semantic_v2_ready: bool
    blockers: list[str]
    policy_digest: str


@dataclass(frozen=True)
class ResolvedModelPolicy:
    base_url: str
    config_version: int
    key: str = field(repr=False)
    primary: ModelSpec
    verifiers: tuple[ModelSpec, ...]
    quorum: int
    protocol_version: Protocol
    policy_digest: str
    credential_fingerprint: str = ""


def slot_error(primary: str, first: str, second: str) -> str | None:
    if second and not first:
        return "第二核验模型需要先配置第一核验模型"
    names = [name for name in (primary, first, second) if name]
    if len(set(names)) != len(names):
        return "生成模型和各核验模型必须互不相同"
    return None


def _effective_budget(settings: Settings, model: str, *, stage2: bool) -> ModelBudget | None:
    budget = settings.platform_model_budgets.get(model)
    if budget is None or stage2:
        return budget
    return budget.model_copy(
        update=dict(
            synthesis_output=None,
            synthesis_response_bytes=None,
            synthesis_reduce_bytes=None,
        )
    )


def lock_platform_config(db: Session, *, exclusive: bool) -> None:
    if db.get_bind().dialect.name == "postgresql":
        fn = "pg_advisory_xact_lock" if exclusive else "pg_advisory_xact_lock_shared"
        db.execute(text(f"SELECT {fn}(hashtext('platform-model-config'), 0)"))


def read_policy_snapshot(
    db: Session, settings: Settings, *, lock_read: bool = False
) -> VerificationPolicyData:
    if lock_read:
        lock_platform_config(db, exclusive=False)
    stmt = select(PlatformModelConfig).filter_by(config_id="default")
    if lock_read:
        stmt = stmt.with_for_update(read=True)
    cfg = db.scalar(stmt)
    bound = (
        db.scalar(
            select(Credential.credential_id).filter_by(
                owner_type="platform", owner_id="platform", purpose=PURPOSE_PLATFORM_LLM_SK
            )
        )
        is not None
    )
    return build_verification_policy(cfg, cred_bound=bound, settings=settings)


def build_verification_policy(
    cfg: PlatformModelConfig | None, *, cred_bound: bool, settings: Settings
) -> VerificationPolicyData:
    primary = (cfg.default_distill_model or "") if cfg else ""
    first = (cfg.default_verify_model or "") if cfg else ""
    second = (cfg.secondary_verify_model or "") if cfg else ""
    verifiers = [name for name in (first, second) if name]
    independent = len(set(verifiers) - {primary})
    approved_gateway = bool(
        cfg
        and cfg.base_url
        and cfg.base_url.rstrip("/") in settings.parsed_approved_litellm_base_urls
    )
    blockers = []
    if not cred_bound:
        blockers.append("未绑定平台凭据")
    if not approved_gateway:
        blockers.append("未配置获准的平台网关")
    if not primary:
        blockers.append("未配置生成模型")
    if problem := slot_error(primary, first, second):
        blockers.append(problem)
    if not independent:
        blockers.append("至少需要一个独立核验模型")
    versions = {}
    disable_thinking = {}
    slot_roles = (("生成模型", primary), ("核验模型 1", first), ("核验模型 2", second))
    for role_label, name in slot_roles:
        if not name:
            continue
        stage1_budget = _effective_budget(settings, name, stage2=False)
        stage2_budget = _effective_budget(settings, name, stage2=True)
        versions[name] = [
            stage1_budget.version if stage1_budget else None,
            stage2_budget.version if stage2_budget else None,
        ]
        disable_thinking[name] = name in settings.zone_a_disable_thinking_models
        stage1_ok = bool(
            stage1_budget
            and stage1_budget.input_limit > 0
            and (role_label == "生成模型" or stage1_budget.audit_input_limit > 0)
        )
        stage2_ok = bool(
            stage2_budget
            and stage2_budget.input_limit > 0
            and (role_label == "生成模型" or stage2_budget.audit_input_limit > 0)
        )
        if not (stage1_ok and stage2_ok):
            blockers.append(f"{role_label}缺少可用的模型预算")
    signature = [
        cfg.version if cfg else None,
        cfg.base_url if cfg else None,
        approved_gateway,
        primary,
        first,
        second,
        settings.stage1_verification_protocol,
        settings.stage2_verification_protocol,
        versions,
        disable_thinking,
        cred_bound,
    ]
    return VerificationPolicyData(
        stage1_protocol=settings.stage1_verification_protocol,
        stage2_protocol=settings.stage2_verification_protocol,
        primary_model=primary,
        verifier_models=verifiers,
        independent_verifier_count=independent,
        quorum_required=independent,
        semantic_v2_ready=not blockers,
        blockers=blockers,
        policy_digest=sha256(json.dumps(signature, sort_keys=True).encode()).hexdigest(),
    )


def resolve_model_policy(
    engine: Engine,
    settings: Settings,
    *,
    stage2: bool = False,
    protocol_version: Protocol | None = None,
) -> ResolvedModelPolicy:
    protocol = protocol_version or (
        settings.stage2_verification_protocol if stage2 else settings.stage1_verification_protocol
    )
    if protocol_version is not None:
        selector = "stage2_verification_protocol" if stage2 else "stage1_verification_protocol"
        settings = settings.model_copy(update={selector: protocol})

    def spec(role: Role, model: str) -> ModelSpec:
        budget = _effective_budget(settings, model, stage2=stage2)
        if not budget or (
            protocol == "semantic_v2"
            and (not budget.input_limit or (role != "primary" and not budget.audit_input_limit))
        ):
            raise AppError(
                status_code=412, code="MODEL_WINDOW_UNKNOWN", message=f"{role} 缺少可用的模型预算"
            )
        response_limit = (
            budget.audit_response_byte_limit
            if protocol == "semantic_v2" and role != "primary" and budget.configured_audit
            else budget.response_byte_limit
        )
        wire_limit = (
            max(65_536, 2 * response_limit) if stage2 or protocol == "semantic_v2" else 65_536
        )
        return ModelSpec(
            role,
            model,
            budget,
            model in settings.zone_a_disable_thinking_models,
            wire_limit,
        )

    with create_session_factory(engine).begin() as db:
        if engine.dialect.name == "sqlite":
            db.connection().exec_driver_sql("BEGIN")
        cfg = db.scalar(
            select(PlatformModelConfig).filter_by(config_id="default").with_for_update(read=True)
        )
        if not cfg or not cfg.default_distill_model:
            raise AppError(status_code=412, code="MODEL_POLICY_INVALID", message="未配置生成模型")
        primary, first, second = (
            cfg.default_distill_model,
            cfg.default_verify_model,
            cfg.secondary_verify_model,
        )
        if protocol == "semantic_v2":
            problem = slot_error(primary, first, second)
            if problem or not first:
                raise AppError(
                    status_code=412,
                    code="MODEL_POLICY_INVALID",
                    message=problem or "至少需要一个独立核验模型",
                )
        url = _validate_approved_gateway(cfg.base_url, settings)
        generator = spec("primary", primary)
        verifiers = [spec("verifier_1", first or primary)]
        if protocol == "semantic_v2" and second:
            verifiers.append(spec("verifier_2", second))
        key = resolve_credential_secret(
            engine,
            settings,
            db=db,
            owner_type="platform",
            owner_id="platform",
            purpose=PURPOSE_PLATFORM_LLM_SK,
        ).secret
        cred_row = db.scalar(
            select(Credential).where(
                Credential.owner_type == "platform",
                Credential.owner_id == "platform",
                Credential.purpose == PURPOSE_PLATFORM_LLM_SK,
            )
        )
        cred_fp = (
            sha256(
                f"{cred_row.credential_id}:{cred_row.version}:{cred_row.ciphertext_b64}".encode()
            ).hexdigest()
            if cred_row is not None
            else ""
        )
        policy = build_verification_policy(cfg, cred_bound=True, settings=settings)
        quorum = policy.quorum_required if protocol == "semantic_v2" else 1
        return ResolvedModelPolicy(
            url,
            cfg.version,
            key,
            generator,
            tuple(verifiers),
            quorum,
            protocol,
            policy.policy_digest,
            cred_fp,
        )
