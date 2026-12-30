"""Resolve platform model slots and credentials from one configuration snapshot."""

import json
from dataclasses import dataclass, field
from hashlib import sha256
from typing import Literal

from pydantic import BaseModel
from sqlalchemy import Engine, select, text, true
from sqlalchemy.orm import Session, aliased

from semantica_agent.config import Settings
from semantica_agent.core import llm_protocol
from semantica_agent.core.errors import AppError
from semantica_agent.core.structured_output import (
    StructuredOutputProfile,
    prepare_structured_request,
)
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.credentials.models import Credential
from semantica_agent.modules.credentials.usecases import (
    PURPOSE_PLATFORM_LLM_SK,
    _validate_approved_gateway,
    resolve_credential_row,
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
    supports_disable_thinking: bool = False
    adaptive_thinking: bool = False
    use_max_completion_tokens: bool = False
    structured_output_profile: StructuredOutputProfile | None = None
    protocol: llm_protocol.Protocol = "openai_chat"
    anthropic_version: str | None = None
    auth_mode: llm_protocol.AuthMode = "bearer"

    def __post_init__(self):
        if self.protocol == "anthropic_messages" and self.anthropic_version is None:
            object.__setattr__(self, "anthropic_version", "2023-06-01")


StageFamily = Literal["extract", "repair", "inventory", "audit", "verify", "cross_piece", "reduce"]


@dataclass(frozen=True)
class StageThinkingPolicy:
    thinking_mode: Literal["disabled", "adaptive"] | None
    reasoning_effort: Literal["low", "medium"] | None
    authorized_output_tokens: int
    reasoning_reserve: int
    structured_output_profile: StructuredOutputProfile | None
    use_max_completion_tokens: bool


def stage_thinking_policy(
    spec: ModelSpec,
    stage_family: StageFamily,
    *,
    stage2: bool = False,
    profile: StructuredOutputProfile | None = None,
) -> StageThinkingPolicy:
    if stage_family in ("extract", "repair", "inventory"):
        minimal = True
    elif stage_family in ("audit", "verify", "cross_piece", "reduce"):
        minimal = False
    else:
        raise ValueError("unknown stage family")
    effective_profile = profile if profile is not None else spec.structured_output_profile
    rejected = effective_profile.rejected_parameter if effective_profile is not None else None
    # An explicit deployment override applies unless the gateway rejected `thinking`.
    # Responses has no thinking-disable field, so its reasoning reserve stays in force.
    was_disabled = getattr(spec, "protocol", "openai_chat") != "openai_responses" and (
        spec.disable_thinking or (minimal and spec.supports_disable_thinking)
    )
    disabled = False if rejected == "thinking" else was_disabled
    if stage_family == "reduce":
        family = "stage2_extract" if spec.role == "primary" else "stage2_audit"
    elif stage_family == "cross_piece":
        family = "cross_piece_audit"
    elif stage_family == "verify":
        family = "stage2_audit"
    else:
        family = f"stage{2 if stage2 else 1}_{stage_family}"
    capacity = spec.window.capacity_for(
        stage_family=family, wire_limit=spec.wire_limit, disable_thinking=disabled
    )
    thinking_mode: Literal["disabled", "adaptive"] | None = (
        None
        if rejected == "thinking"
        else "disabled"
        if disabled
        else "adaptive"
        if spec.adaptive_thinking
        else None
    )
    reasoning_effort: Literal["low", "medium"] | None = (
        None
        if was_disabled or rejected in ("reasoning_effort", "output_config", "output_config.format")
        else "low"
        if minimal
        else "medium"
    )
    return StageThinkingPolicy(
        thinking_mode=thinking_mode,
        reasoning_effort=reasoning_effort,
        authorized_output_tokens=capacity.output_tokens,
        reasoning_reserve=capacity.reasoning_tokens,
        structured_output_profile=effective_profile,
        use_max_completion_tokens=(
            False if rejected == "max_completion_tokens" else spec.use_max_completion_tokens
        ),
    )


def check_output_budget_split(
    predicted_visible_tokens: int, reasoning_reserve: int, authorized_output_tokens: int
) -> None:
    if any(
        type(value) is not int or value < 0
        for value in (predicted_visible_tokens, reasoning_reserve, authorized_output_tokens)
    ):
        raise ValueError("invalid output token budget")
    if predicted_visible_tokens + reasoning_reserve > authorized_output_tokens:
        raise ValueError("visible output and reasoning exceed authorized output tokens")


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
class EscalationSpec:
    model: str
    protocol: llm_protocol.Protocol
    reasoning_effort: Literal["low", "medium", "high"] | None
    base_url: str
    auth_mode: llm_protocol.AuthMode
    anthropic_version: str | None
    thinking_mode: Literal["adaptive", "disabled"] | None
    window: ModelBudget
    disable_thinking: bool
    wire_limit: int
    stage1_task_cap: int
    stage2_run_cap: int
    config_fingerprint: str
    structured_output_profile: StructuredOutputProfile | None = None

    def prepare_semantic(self, system_prompt, user_content, reserve, schema):
        if not self.structured_output_profile:
            return self.prepare(system_prompt, user_content, reserve), None
        return prepare_structured_request(
            protocol=self.protocol,
            model=self.model,
            system_prompt=system_prompt,
            user_content=user_content,
            max_output_tokens=reserve,
            profile=self.structured_output_profile,
            model_cls=schema,
            reasoning_effort=self.reasoning_effort,
            auth_mode=self.auth_mode,
            anthropic_version=self.anthropic_version,
            thinking_mode=self.thinking_mode,
            disable_thinking=self.disable_thinking,
        )

    def prepare(self, system_prompt, user_content, reserve):
        return llm_protocol.prepare_request(
            protocol=self.protocol,
            model=self.model,
            system_prompt=system_prompt,
            user_content=user_content,
            max_output_tokens=reserve,
            reasoning_effort=self.reasoning_effort,
            auth_mode=self.auth_mode,
            anthropic_version=self.anthropic_version,
            thinking_mode=self.thinking_mode,
            disable_thinking=self.disable_thinking,
            json_object_mode=self.protocol == "openai_chat",
        )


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
    escalation: EscalationSpec | None = None
    legacy_policy_digest: str = ""

    def require_dual_verification(self) -> None:
        models = (self.primary, *self.verifiers)
        if (
            self.protocol_version != "semantic_v2"
            or self.quorum != 2
            or tuple(m.role for m in models) != ("primary", "verifier_1", "verifier_2")
            or not all(m.model and m.model.strip() for m in models)
            or slot_error(*(m.model for m in models))
        ):
            raise AppError.precondition_failed("MODEL_POLICY_INVALID", "需要两个独立核验模型")


def slot_error(primary: str, first: str, second: str) -> str | None:
    if second and not first:
        return "第二核验模型需要先配置第一核验模型"
    names = [name.strip() for name in (primary, first, second) if name]
    if any(not name for name in names):
        return "模型名不能为空白"
    if len(set(names)) != len(names):
        return "生成模型和各核验模型必须互不相同"
    return None


def _effective_budget(
    settings: Settings,
    model: str,
    *,
    stage2: bool,
    protocol: Protocol = "semantic_v2",
) -> ModelBudget | None:
    budget = settings.platform_model_budgets.get(model)
    if budget is None:
        return None
    updates = {}
    if not stage2:
        updates.update(
            synthesis_output=None,
            synthesis_response_bytes=None,
            synthesis_reduce_bytes=None,
        )
    if protocol != "semantic_v2" and budget.structured_output_mode is not None:
        updates["structured_output_mode"] = None
    return budget.model_copy(update=updates) if updates else budget


def _escalation(settings, url, slots, *, stage2):
    model = settings.llm_escalation_model
    cap1 = settings.llm_escalation_stage1_task_cap
    cap2 = settings.llm_escalation_stage2_run_cap
    stage_cap = cap2 if stage2 else cap1
    if not model or not stage_cap:
        return None
    protocol = settings.llm_escalation_protocol
    disabled = model in settings.zone_a_disable_thinking_models
    effort = settings.llm_escalation_reasoning_effort
    if not protocol or model in slots or (protocol == "anthropic_messages" and disabled and effort):
        raise AppError.precondition_failed(
            "MODEL_POLICY_INVALID", "升级模型配置无效或与现有模型重复"
        )
    window = _effective_budget(settings, model, stage2=stage2)
    stage_fits = bool(
        window
        and (window.input_limit > 0 if stage2 else window.window > window.output + window.margin)
    )
    if not stage_fits:
        raise AppError.precondition_failed("MODEL_WINDOW_UNKNOWN", "升级模型缺少可用的模型预算")
    gateway = _validate_approved_gateway(settings.llm_escalation_base_url or url, settings)
    wire = max(65_536, 2 * window.response_byte_limit)
    options = (
        model,
        protocol,
        effort,
        gateway,
        settings.llm_escalation_auth_mode or "bearer",
        settings.llm_escalation_anthropic_version,
        settings.llm_escalation_thinking_mode,
    )
    limits = (disabled, wire, cap1, cap2)
    identity = json.dumps(
        (*options, window.version, disabled, wire, "stage2" if stage2 else "stage1", stage_cap),
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return EscalationSpec(*options, window, *limits, sha256(identity.encode()).hexdigest())


def lock_platform_config(db: Session, *, exclusive: bool) -> None:
    if db.get_bind().dialect.name == "postgresql":
        fn = "pg_advisory_xact_lock" if exclusive else "pg_advisory_xact_lock_shared"
        db.execute(text(f"SELECT {fn}(hashtext('platform-model-config'), 0)"))


def read_policy_snapshot(
    db: Session, settings: Settings, *, lock_read: bool = False, stage2: bool | None = None
) -> VerificationPolicyData:
    if lock_read:
        lock_platform_config(db, exclusive=False)
    stmt = select(PlatformModelConfig).filter_by(config_id="default")
    if lock_read:
        stmt = stmt.with_for_update(read=True)
    config = aliased(PlatformModelConfig, stmt.subquery())
    credential = select(Credential.credential_id).filter_by(
        owner_type="platform", owner_id="platform", purpose=PURPOSE_PLATFORM_LLM_SK
    )
    # The binding can exist before platform setup. Keep the one-row result in that case
    # and lock only the actual config row inside the subquery.
    binding = select(credential.exists().label("bound")).subquery()
    cfg, bound = db.execute(
        select(config, binding.c.bound)
        .select_from(binding)
        .outerjoin(config, true())
        .execution_options(populate_existing=True)
    ).one()
    return build_verification_policy(cfg, cred_bound=bound, settings=settings, stage2=stage2)


def build_verification_policy(
    cfg: PlatformModelConfig | None,
    *,
    cred_bound: bool,
    settings: Settings,
    stage2: bool | None = None,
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
    if independent != 2:
        blockers.append("需要两个独立核验模型")
    versions = {}
    disable_thinking = {}
    slot_roles = (("生成模型", primary), ("核验模型 1", first), ("核验模型 2", second))
    for role_label, name in slot_roles:
        if not name:
            continue
        stage1_budget = _effective_budget(
            settings, name, stage2=False, protocol=settings.stage1_verification_protocol
        )
        stage2_budget = _effective_budget(
            settings, name, stage2=True, protocol=settings.stage2_verification_protocol
        )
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
    if stage2 is not False and settings.stage2_partial_quarantine_enabled:
        signature.append({"partial_quarantine_enabled": True})
    if settings.escalation_enabled:
        fingerprints = {}
        stages = (stage2,) if stage2 is not None else (False, True)
        for is_stage2 in stages:
            label = "stage2" if is_stage2 else "stage1"
            try:
                spec = _escalation(
                    settings,
                    cfg.base_url if cfg else None,
                    (primary, first, second),
                    stage2=is_stage2,
                )
            except AppError as exc:
                blockers.append(f"{label} {exc.message}")
                fingerprints[label] = exc.code
            else:
                if spec:
                    fingerprints[label] = spec.config_fingerprint
        if fingerprints:
            signature.append({"escalation-v1": fingerprints})
    return VerificationPolicyData(
        stage1_protocol=settings.stage1_verification_protocol,
        stage2_protocol=settings.stage2_verification_protocol,
        primary_model=primary,
        verifier_models=verifiers,
        independent_verifier_count=independent,
        quorum_required=2,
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
        budget = _effective_budget(settings, model, stage2=stage2, protocol=protocol)
        if not budget or (
            protocol == "semantic_v2"
            and (not budget.input_limit or (role != "primary" and not budget.audit_input_limit))
        ):
            raise AppError.precondition_failed("MODEL_WINDOW_UNKNOWN", f"{role} 缺少可用的模型预算")
        response_limit = (
            budget.audit_response_byte_limit
            if protocol == "semantic_v2" and role != "primary" and budget.configured_audit
            else budget.response_byte_limit
        )
        wire_limit = (
            max(65_536, 2 * response_limit) if stage2 or protocol == "semantic_v2" else 65_536
        )
        structured_output_profile = None
        if protocol == "semantic_v2" and budget.structured_output_mode is not None:
            mode = budget.structured_output_mode
            structured_output_profile = StructuredOutputProfile(
                preferred_mode=mode,
                fallback_mode=(
                    "json_object"
                    if mode in ("json_schema", "forced_tool")
                    else "prompt"
                    if mode == "json_object"
                    else None
                ),
                schema_name="semantic",
                schema_version="v3",
                tool_name="emit_semantic" if mode == "forced_tool" else None,
            )
        return ModelSpec(
            role,
            model,
            budget,
            model in settings.zone_a_disable_thinking_models,
            wire_limit,
            structured_output_profile=structured_output_profile,
        )

    with create_session_factory(engine).begin() as db:
        if engine.dialect.name == "sqlite":
            db.connection().exec_driver_sql("BEGIN")
        cfg = db.scalar(
            select(PlatformModelConfig).filter_by(config_id="default").with_for_update(read=True)
        )
        if not cfg or not cfg.default_distill_model:
            raise AppError.precondition_failed("MODEL_POLICY_INVALID", "未配置生成模型")
        primary, first, second = (
            cfg.default_distill_model,
            cfg.default_verify_model,
            cfg.secondary_verify_model,
        )
        problem = slot_error(primary, first, second)
        if problem or not first or (protocol == "semantic_v2" and not second):
            raise AppError.precondition_failed(
                "MODEL_POLICY_INVALID", problem or "需要独立核验模型"
            )
        url = _validate_approved_gateway(cfg.base_url, settings)
        generator = spec("primary", primary)
        verifiers = [spec("verifier_1", first)]
        if protocol == "semantic_v2" and second:
            verifiers.append(spec("verifier_2", second))
        escalation = (
            _escalation(settings, url, (primary, first, second), stage2=stage2)
            if protocol == "semantic_v2"
            else None
        )
        credential, row = resolve_credential_row(
            db,
            settings,
            owner_type="platform",
            owner_id="platform",
            purpose=PURPOSE_PLATFORM_LLM_SK,
        )
        cred_fp = sha256(
            f"{row.credential_id}:{row.version}:{row.ciphertext_b64}".encode()
        ).hexdigest()
        legacy_digest = ""
        if escalation:
            base = settings.model_copy(
                update=dict(llm_escalation_stage1_task_cap=0, llm_escalation_stage2_run_cap=0)
            )
            legacy_digest = build_verification_policy(
                cfg, cred_bound=True, settings=base, stage2=stage2
            ).policy_digest
        policy = build_verification_policy(cfg, cred_bound=True, settings=settings, stage2=stage2)
        quorum = policy.quorum_required if protocol == "semantic_v2" else 1
        return ResolvedModelPolicy(
            url,
            cfg.version,
            credential.secret,
            generator,
            tuple(verifiers),
            quorum,
            protocol,
            policy.policy_digest,
            cred_fp,
            escalation,
            legacy_digest,
        )
