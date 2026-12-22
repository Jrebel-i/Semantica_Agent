"""Resolve platform model slots and credentials from one configuration snapshot."""

import json
from dataclasses import dataclass, field
from hashlib import sha256
from typing import Literal

from pydantic import BaseModel
from sqlalchemy import Engine, select

from semantica_agent.config import Settings
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory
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


def slot_error(primary: str, first: str, second: str) -> str | None:
    if second and not first:
        return "第二核验模型需要先配置第一核验模型"
    names = [name for name in (primary, first, second) if name]
    if len(set(names)) != len(names):
        return "生成模型和各核验模型必须互不相同"
    return None


def build_verification_policy(
    cfg: PlatformModelConfig | None, *, cred_bound: bool, settings: Settings
) -> VerificationPolicyData:
    primary = (cfg.default_distill_model or "") if cfg else ""
    first = (cfg.default_verify_model or "") if cfg else ""
    second = (cfg.secondary_verify_model or "") if cfg else ""
    verifiers = [name for name in (first, second) if name]
    independent = len(set(verifiers) - {primary})
    blockers = []
    if not cred_bound:
        blockers.append("未绑定平台凭据")
    if (
        not cfg
        or not cfg.base_url
        or cfg.base_url.rstrip("/") not in settings.parsed_approved_litellm_base_urls
    ):
        blockers.append("未配置获准的平台网关")
    if not primary:
        blockers.append("未配置生成模型")
    if problem := slot_error(primary, first, second):
        blockers.append(problem)
    if not independent:
        blockers.append("至少需要一个独立核验模型")
    versions = {}
    for name in [primary, *verifiers]:
        if not name:
            continue
        budget = settings.platform_model_budgets.get(name)
        versions[name] = budget.version if budget else None
        if (
            not budget
            or not budget.input_limit
            or (name in verifiers and not budget.audit_input_limit)
        ):
            blockers.append(f"{name} 缺少可用的模型预算")
    signature = [
        cfg.version if cfg else None,
        cfg.base_url if cfg else None,
        primary,
        first,
        second,
        settings.stage1_verification_protocol,
        settings.stage2_verification_protocol,
        versions,
        cred_bound,
    ]
    return VerificationPolicyData(
        stage1_protocol=settings.stage1_verification_protocol,
        stage2_protocol=settings.stage2_verification_protocol,
        primary_model=primary,
        verifier_models=verifiers,
        independent_verifier_count=independent,
        quorum_required=max(1, len(verifiers)),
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
        budget = settings.platform_model_budgets.get(model)
        if budget and not stage2:
            budget = budget.model_copy(
                update=dict(
                    synthesis_output=None,
                    synthesis_response_bytes=None,
                    synthesis_reduce_bytes=None,
                )
            )
        if not budget or (
            protocol == "semantic_v2"
            and (not budget.input_limit or (role != "primary" and not budget.audit_input_limit))
        ):
            raise AppError(
                status_code=412, code="MODEL_WINDOW_UNKNOWN", message=f"{role} 缺少可用的模型预算"
            )
        return ModelSpec(
            role,
            model,
            budget,
            model in settings.zone_a_disable_thinking_models,
            max(65_536, 2 * budget.response_byte_limit) if stage2 else 65_536,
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
        if second:
            verifiers.append(spec("verifier_2", second))
        key = resolve_credential_secret(
            engine,
            settings,
            db=db,
            owner_type="platform",
            owner_id="platform",
            purpose=PURPOSE_PLATFORM_LLM_SK,
        ).secret
        policy = build_verification_policy(cfg, cred_bound=True, settings=settings)
        return ResolvedModelPolicy(
            url,
            cfg.version,
            key,
            generator,
            tuple(verifiers),
            policy.quorum_required,
            protocol,
            policy.policy_digest,
        )
