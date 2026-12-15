"""Project-scoped MCP Service Account issuance, revocation, and S08 verification."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, Field, field_validator
from sqlalchemy import Engine, select
from sqlalchemy.exc import SQLAlchemyError

from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.credentials.models import Credential
from semantica_agent.modules.credentials.usecases import PURPOSE_USER_DTB_DEV_KEY
from semantica_agent.modules.iam.authz import (
    compute_effective_project_permissions,
    get_project_effective_permissions,
    require_permission,
)
from semantica_agent.modules.iam.models import IamRole, IamUser
from semantica_agent.modules.iam.permissions import ALL_PERMISSIONS
from semantica_agent.modules.iam.usecases import (
    SessionData,
    _as_utc,
    _format_utc,
    _parse_permissions,
    _record_audit,
    _utc_now,
)
from semantica_agent.modules.projects.models import Project, ProjectMember
from semantica_agent.modules.workspace.models import McpServiceAccount

ServiceAccountStatus = Literal["active", "expired", "revoked"]
ServiceAccountStatusFilter = Literal["all", "active", "expired", "revoked"]

_NAME_SUFFIX_PATTERN = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,31}$")
_TOKEN_PREFIX = "sda_sa_"
_SECRET_PLACEHOLDER = "<YOUR_MCP_SA_SECRET>"
_ORIGIN_PLACEHOLDER = "<YOUR_SEMANTICA_ORIGIN>"


@dataclass(frozen=True, slots=True)
class _ScopeSpec:
    code: str
    label: str
    description: str
    required_permissions: tuple[str, ...]
    covered_scopes: tuple[str, ...]
    requires_warehouse: bool = False
    requires_dtb_key: bool = False


_SCOPE_ORDER: tuple[str, ...] = ("knowledge_read", "knowledge_and_query", "retrieval_debug")
_SCOPE_SPECS: dict[str, _ScopeSpec] = {
    "knowledge_read": _ScopeSpec(
        code="knowledge_read",
        label="仅知识检索",
        description="仅限检索与精读获授权项目的 A/C/B 知识资产与工单，不可取样或执行 SQL",
        required_permissions=("ask:chat",),
        covered_scopes=("knowledge_read",),
    ),
    "knowledge_and_query": _ScopeSpec(
        code="knowledge_and_query",
        label="知识检索与只读取数",
        description="包含知识检索、SQL 三重校验及个人 DTB Dev Key 只读取数（仅数仓项目）",
        required_permissions=("ask:chat",),
        covered_scopes=("knowledge_read", "knowledge_and_query"),
        requires_warehouse=True,
        requires_dtb_key=True,
    ),
    "retrieval_debug": _ScopeSpec(
        code="retrieval_debug",
        label="检索与诊断只读",
        description=(
            "允许本地调试四路混合检索分数与证据溯源，需同时具备 ask:chat 与 retrieval:debug"
        ),
        required_permissions=("ask:chat", "retrieval:debug"),
        covered_scopes=("knowledge_read", "retrieval_debug"),
    ),
}


def build_mcp_cli_command_template(project_id: str) -> str:
    """Return a sanitized CLI connection snippet using ONLY placeholders (never secrets)."""
    cleaned = project_id.strip()
    return (
        f"claude mcp add --transport http semantica-{cleaned} "
        f"{_ORIGIN_PLACEHOLDER}/mcp/{cleaned} "
        f'--header "Authorization: Bearer {_SECRET_PLACEHOLDER}"'
    )


def _hash_secret(salt: str, plaintext_secret: str) -> str:
    return hashlib.sha256(f"{salt}:{plaintext_secret}".encode()).hexdigest()


def _mask_sa_secret(plaintext_secret: str) -> str:
    tail = plaintext_secret[-4:] if len(plaintext_secret) >= 4 else "••••"
    return f"{_TOKEN_PREFIX}••••{tail}"


def _parse_sa_token(raw_token: str) -> str | None:
    cleaned = raw_token.strip()
    if not cleaned.startswith(_TOKEN_PREFIX):
        return None
    remainder = cleaned[len(_TOKEN_PREFIX) :]
    if "." not in remainder:
        return None
    sa_id, secret_body = remainder.split(".", 1)
    if not sa_id.startswith("sa_") or len(sa_id) < 6 or not secret_body:
        return None
    return sa_id


def _has_user_dtb_dev_key(session, user_id: str) -> bool:  # type: ignore[no-untyped-def]
    cred_id = session.scalar(
        select(Credential.credential_id).where(
            Credential.owner_type == "user",
            Credential.owner_id == user_id,
            Credential.purpose == PURPOSE_USER_DTB_DEV_KEY,
        )
    )
    return cred_id is not None


def _compute_sa_status(row: McpServiceAccount, ts: datetime) -> ServiceAccountStatus:
    if row.revoked_at is not None:
        return "revoked"
    if _as_utc(row.expires_at) <= ts:
        return "expired"
    return "active"


class ServiceAccountScopeOption(BaseModel):
    """Selectable scope metadata shown before issuing an MCP Service Account."""

    code: str
    label: str
    description: str
    required_permissions: list[str]
    disabled_reason: str | None = None


class IssuableProjectOption(BaseModel):
    """Authorized active project option with caller-bounded selectable scopes."""

    project_id: str
    name: str
    project_type: str
    mcp_endpoint_path: str
    cli_command_template: str
    scopes: list[ServiceAccountScopeOption] = Field(default_factory=list)


class ServiceAccountItem(BaseModel):
    """Non-secret persisted view of an issued MCP Service Account."""

    sa_id: str
    owner_user_id: str
    owner_username: str
    project_id: str
    project_name: str
    project_type: str
    client_id: str
    name_suffix: str
    scope: str
    scope_label: str
    required_permissions: list[str] = Field(default_factory=list)
    secret_prefix: str
    status: ServiceAccountStatus
    expires_at_utc: str
    revoked_at_utc: str | None = None
    last_used_at_utc: str | None = None
    created_at_utc: str
    mcp_endpoint_path: str


class ServiceAccountListData(BaseModel):
    """Paginated list of caller-owned MCP Service Accounts plus issuable project options."""

    items: list[ServiceAccountItem] = Field(default_factory=list)
    total: int
    page: int
    page_size: int
    issuable_projects: list[IssuableProjectOption] = Field(default_factory=list)


class CreateServiceAccountInput(BaseModel):
    """Payload for POST /api/v1/me/service-accounts."""

    project_id: str = Field(min_length=2, max_length=64)
    name_suffix: str = Field(min_length=1, max_length=32)
    scope: str = Field(min_length=1, max_length=64)
    expires_days: int = Field(default=90, ge=1, le=365)

    @field_validator("project_id", "name_suffix", "scope", mode="before")
    @classmethod
    def _strip_strings(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip()
        return value


class CreateServiceAccountData(BaseModel):
    """Creation response carrying the ONE-TIME plaintext `client_secret`."""

    service_account: ServiceAccountItem
    client_secret: str
    mcp_endpoint_path: str
    cli_command_template: str
    one_time_notice: str


class RevokeServiceAccountData(BaseModel):
    """Response payload for DELETE /api/v1/me/service-accounts/{sa_id}."""

    sa_id: str
    client_id: str
    project_id: str
    status: Literal["revoked"] = "revoked"
    revoked_at_utc: str
    already_revoked: bool = False


class VerifyServiceAccountInput(BaseModel):
    """Payload for POST /api/v1/me/service-accounts/verify."""

    project_id: str = Field(min_length=2, max_length=64)
    required_scope: str | None = Field(default=None, max_length=64)
    required_permission: str | None = Field(default=None, max_length=64)

    @field_validator("project_id", "required_scope", "required_permission", mode="before")
    @classmethod
    def _strip_verify_strings(cls, value: object) -> object:
        if isinstance(value, str):
            stripped = value.strip()
            return stripped or None
        return value


class VerifiedMcpServiceAccount(BaseModel):
    """Verified caller identity and effective bounded scope returned to S08 MCP handlers."""

    sa_id: str
    client_id: str
    owner_user_id: str
    owner_username: str
    project_id: str
    project_type: str
    scope: str
    effective_permissions: list[str]
    expires_at_utc: str
    last_used_at_utc: str


def _serialize_sa_item(
    row: McpServiceAccount,
    *,
    owner_username: str,
    project_name: str,
    project_type: str,
    ts: datetime,
) -> ServiceAccountItem:
    spec = _SCOPE_SPECS.get(row.scope)
    req_perms = _parse_permissions(row.required_permissions_json)
    return ServiceAccountItem(
        sa_id=row.sa_id,
        owner_user_id=row.owner_user_id,
        owner_username=owner_username,
        project_id=row.project_id,
        project_name=project_name,
        project_type=project_type,
        client_id=row.client_id,
        name_suffix=row.name_suffix,
        scope=row.scope,
        scope_label=spec.label if spec else row.scope,
        required_permissions=req_perms,
        secret_prefix=row.secret_prefix,
        status=_compute_sa_status(row, ts),
        expires_at_utc=_format_utc(row.expires_at),
        revoked_at_utc=_format_utc(row.revoked_at) if row.revoked_at is not None else None,
        last_used_at_utc=_format_utc(row.last_used_at) if row.last_used_at is not None else None,
        created_at_utc=_format_utc(row.created_at),
        mcp_endpoint_path=f"/mcp/{row.project_id}",
    )


def _build_issuable_projects(
    actor: SessionData,
    *,
    has_dtb_dev_key: bool,
) -> list[IssuableProjectOption]:
    options: list[IssuableProjectOption] = []
    for entry in actor.authorized_projects:
        project_id = str(entry.get("project_id") or "")
        status = str(entry.get("status") or "")
        project_type = str(entry.get("type") or "warehouse")
        project_name = str(entry.get("name") or project_id)
        if not project_id or status != "active":
            continue
        raw_eff = entry.get("effective_permissions")
        eff_set = {str(p) for p in raw_eff} if isinstance(raw_eff, list) else set()
        if "ask:chat" not in eff_set:
            continue

        scope_options: list[ServiceAccountScopeOption] = []
        for scope_code in _SCOPE_ORDER:
            spec = _SCOPE_SPECS[scope_code]
            if not set(spec.required_permissions).issubset(eff_set):
                continue
            disabled_reason: str | None = None
            if spec.requires_warehouse and project_type != "warehouse":
                disabled_reason = "纯知识项目（仅 A+C）不支持物理表取数范围"
            elif spec.requires_dtb_key and not has_dtb_dev_key:
                disabled_reason = "请先在「账号与凭据」绑定个人 DTB Dev Key 后再签发取数范围"
            scope_options.append(
                ServiceAccountScopeOption(
                    code=spec.code,
                    label=spec.label,
                    description=spec.description,
                    required_permissions=list(spec.required_permissions),
                    disabled_reason=disabled_reason,
                )
            )
        if not scope_options:
            continue
        options.append(
            IssuableProjectOption(
                project_id=project_id,
                name=project_name,
                project_type=project_type,
                mcp_endpoint_path=f"/mcp/{project_id}",
                cli_command_template=build_mcp_cli_command_template(project_id),
                scopes=scope_options,
            )
        )
    return options


def list_service_accounts(
    engine: Engine,
    *,
    actor: SessionData,
    project_id: str | None = None,
    search: str | None = None,
    status: ServiceAccountStatusFilter = "all",
    page: int = 1,
    page_size: int = 10,
    now: datetime | None = None,
) -> ServiceAccountListData:
    """List ONLY the authenticated caller's MCP service accounts without exposing secrets."""
    require_permission(actor, "personal:workspace")
    ts = _utc_now(now)
    normalized_page = max(1, page)
    normalized_size = min(max(1, page_size), 100)
    search_needle = (search or "").strip().lower()
    project_filter = (project_id or "").strip() or None

    session_factory = create_session_factory(engine)
    try:
        with session_factory() as session:
            has_dtb = _has_user_dtb_dev_key(session, actor.user.user_id)
            rows = list(
                session.scalars(
                    select(McpServiceAccount)
                    .where(McpServiceAccount.owner_user_id == actor.user.user_id)
                    .order_by(McpServiceAccount.created_at.desc(), McpServiceAccount.sa_id.desc())
                ).all()
            )
            proj_ids = list({r.project_id for r in rows})
            proj_map: dict[str, Project] = {}
            if proj_ids:
                proj_map = {
                    p.project_id: p
                    for p in session.scalars(
                        select(Project).where(Project.project_id.in_(proj_ids))
                    ).all()
                }
    except SQLAlchemyError as exc:
        raise AppError(
            status_code=503,
            code="SERVICE_NOT_READY",
            message="Database dependency unavailable while listing service accounts",
        ) from exc

    filtered: list[ServiceAccountItem] = []
    for row in rows:
        if project_filter and row.project_id != project_filter:
            continue
        proj = proj_map.get(row.project_id)
        item = _serialize_sa_item(
            row,
            owner_username=actor.user.username,
            project_name=proj.name if proj else row.project_id,
            project_type=proj.project_type if proj else "warehouse",
            ts=ts,
        )
        if status != "all" and item.status != status:
            continue
        if search_needle:
            haystack = (
                f"{item.client_id} {item.project_id} {item.project_name} {item.scope_label}"
            ).lower()
            if search_needle not in haystack:
                continue
        filtered.append(item)

    total = len(filtered)
    start = (normalized_page - 1) * normalized_size
    sliced = filtered[start : start + normalized_size]
    return ServiceAccountListData(
        items=sliced,
        total=total,
        page=normalized_page,
        page_size=normalized_size,
        issuable_projects=_build_issuable_projects(actor, has_dtb_dev_key=has_dtb),
    )


def _audit_reference(row: McpServiceAccount) -> str:
    """The unique SA key identifies the owner, project and scope within the 64-char audit field."""
    reference = f"sa_id={row.sa_id};project={row.project_id};scope={row.scope}"
    return reference if len(reference) <= 64 else f"sa_id={row.sa_id};scope={row.scope}"


def create_service_account(
    engine: Engine,
    payload: CreateServiceAccountInput,
    *,
    actor: SessionData,
    request_id: str,
    now: datetime | None = None,
) -> CreateServiceAccountData:
    """Issue a project-scoped MCP SA bounded by caller permissions and return secret ONCE."""
    require_permission(actor, "personal:workspace")
    if not _NAME_SUFFIX_PATTERN.fullmatch(payload.name_suffix):
        raise AppError(
            status_code=422,
            code="VALIDATION_ERROR",
            message="Service account suffix must match ^[a-zA-Z0-9][a-zA-Z0-9_-]{0,31}$",
        )

    if payload.scope not in _SCOPE_SPECS:
        if payload.scope in ALL_PERMISSIONS:
            raise AppError(
                status_code=403,
                code="IAM_PRIVILEGE_ESCALATION_DENIED",
                message=f"Service account scope cannot escalate to '{payload.scope}'",
            )
        raise AppError(
            status_code=422,
            code="VALIDATION_ERROR",
            message=f"Unsupported service account scope '{payload.scope}'",
        )
    spec = _SCOPE_SPECS[payload.scope]

    ts = _utc_now(now)
    expires_at = ts + timedelta(days=payload.expires_days)
    sa_id = f"sa_{uuid4().hex[:12]}"
    plaintext_secret = f"{_TOKEN_PREFIX}{sa_id}.{secrets.token_urlsafe(32)}"
    secret_salt = secrets.token_hex(16)
    secret_hash = _hash_secret(secret_salt, plaintext_secret)
    secret_prefix = _mask_sa_secret(plaintext_secret)

    session_factory = create_session_factory(engine)
    try:
        with session_factory() as session:
            proj = session.scalar(select(Project).where(Project.project_id == payload.project_id))
            if proj is None:
                raise AppError(
                    status_code=404,
                    code="PROJECT_NOT_FOUND",
                    message=f"Project '{payload.project_id}' was not found",
                )
            if proj.status != "active":
                raise AppError(
                    status_code=409,
                    code="PROJECT_ARCHIVED",
                    message=(
                        f"Cannot issue service account for non-active project '{proj.project_id}'"
                    ),
                )

            effective_perms = set(get_project_effective_permissions(actor, proj.project_id))
            if not effective_perms:
                raise AppError(
                    status_code=403,
                    code="IAM_PERMISSION_DENIED",
                    message=f"User lacks access to project '{proj.project_id}'",
                )
            missing_perms = [p for p in spec.required_permissions if p not in effective_perms]
            if missing_perms:
                raise AppError(
                    status_code=403,
                    code="IAM_PRIVILEGE_ESCALATION_DENIED",
                    message=(
                        f"Caller lacks effective permissions {missing_perms} on "
                        f"'{proj.project_id}' required for scope '{spec.code}'"
                    ),
                )

            if spec.requires_warehouse and proj.project_type != "warehouse":
                raise AppError(
                    status_code=422,
                    code="PROJECT_NO_WAREHOUSE_ZONE",
                    message=(
                        f"Project '{proj.project_id}' is knowledge_only "
                        "and does not support warehouse queries"
                    ),
                )
            if spec.requires_dtb_key and not _has_user_dtb_dev_key(session, actor.user.user_id):
                raise AppError(
                    status_code=412,
                    code="CREDENTIAL_DTB_KEY_MISSING",
                    message=(
                        "Personal DTB Dev Key must be bound before issuing 'knowledge_and_query' SA"
                    ),
                )

            client_id = f"sa_{proj.project_id}_{actor.user.username}_{payload.name_suffix}"
            existing = session.scalar(
                select(McpServiceAccount).where(McpServiceAccount.client_id == client_id)
            )
            if existing is not None:
                raise AppError(
                    status_code=409,
                    code="SA_NAME_CONFLICT",
                    message=f"Service account '{client_id}' already exists",
                )

            row = McpServiceAccount(
                sa_id=sa_id,
                owner_user_id=actor.user.user_id,
                project_id=proj.project_id,
                client_id=client_id,
                name_suffix=payload.name_suffix,
                scope=spec.code,
                required_permissions_json=json.dumps(list(spec.required_permissions)),
                secret_prefix=secret_prefix,
                secret_salt=secret_salt,
                secret_hash=secret_hash,
                expires_at=expires_at,
                revoked_at=None,
                revoke_reason=None,
                last_used_at=None,
                created_at=ts,
                updated_at=ts,
            )
            session.add(row)
            _record_audit(
                session,
                action="mcp_sa_created",
                outcome="success",
                request_id=request_id,
                now=ts,
                actor_user_id=actor.user.user_id,
                actor_username=actor.user.username,
                session_id=actor.session_id,
                reason_code=_audit_reference(row),
                project_id=row.project_id,
                target_id=row.sa_id,
            )
            session.commit()
            session.refresh(row)
            serialized = _serialize_sa_item(
                row,
                owner_username=actor.user.username,
                project_name=proj.name,
                project_type=proj.project_type,
                ts=ts,
            )
    except SQLAlchemyError as exc:
        raise AppError(
            status_code=503,
            code="SERVICE_NOT_READY",
            message="Database dependency unavailable while creating service account",
        ) from exc

    return CreateServiceAccountData(
        service_account=serialized,
        client_secret=plaintext_secret,
        mcp_endpoint_path=f"/mcp/{proj.project_id}",
        cli_command_template=build_mcp_cli_command_template(proj.project_id),
        one_time_notice="请立即复制并妥善保存此密钥；关闭弹窗或刷新页面后，服务端与界面均不再展示明文。",
    )


def revoke_service_account(
    engine: Engine,
    sa_id: str,
    *,
    actor: SessionData,
    request_id: str,
    now: datetime | None = None,
) -> RevokeServiceAccountData:
    """Idempotently revoke a caller-owned MCP Service Account so new calls are rejected."""
    require_permission(actor, "personal:workspace")
    ts = _utc_now(now)
    session_factory = create_session_factory(engine)
    try:
        with session_factory() as session:
            row = session.scalar(
                select(McpServiceAccount).where(
                    McpServiceAccount.sa_id == sa_id,
                    McpServiceAccount.owner_user_id == actor.user.user_id,
                )
            )
            if row is None:
                raise AppError(
                    status_code=404,
                    code="SA_NOT_FOUND",
                    message=f"Service account '{sa_id}' was not found",
                )
            already_revoked = row.revoked_at is not None
            if not already_revoked:
                row.revoked_at = ts
                row.revoke_reason = "owner_revoked"
                row.updated_at = ts
                _record_audit(
                    session,
                    action="mcp_sa_revoked",
                    outcome="success",
                    request_id=request_id,
                    now=ts,
                    actor_user_id=actor.user.user_id,
                    actor_username=actor.user.username,
                    session_id=actor.session_id,
                    reason_code=_audit_reference(row),
                    project_id=row.project_id,
                    target_id=row.sa_id,
                )
                session.commit()
            effective_revoked_at = _format_utc(row.revoked_at or ts)
            return RevokeServiceAccountData(
                sa_id=row.sa_id,
                client_id=row.client_id,
                project_id=row.project_id,
                revoked_at_utc=effective_revoked_at,
                already_revoked=already_revoked,
            )
    except SQLAlchemyError as exc:
        raise AppError(
            status_code=503,
            code="SERVICE_NOT_READY",
            message="Database dependency unavailable while revoking service account",
        ) from exc


def verify_mcp_service_account_token(
    engine: Engine,
    *,
    project_id: str,
    bearer_token: str,
    required_scope: str | None = None,
    required_permission: str | None = None,
    now: datetime | None = None,
) -> VerifiedMcpServiceAccount:
    """Authenticate an MCP SA token against expiry, revocation, project binding, and RBAC."""
    sa_id = _parse_sa_token(bearer_token)
    if sa_id is None:
        raise AppError(
            status_code=401,
            code="MCP_SA_INVALID",
            message="Invalid MCP service account credential format",
        )
    ts = _utc_now(now)
    cleaned_project = project_id.strip()

    session_factory = create_session_factory(engine)
    try:
        with session_factory() as session:
            row = session.scalar(select(McpServiceAccount).where(McpServiceAccount.sa_id == sa_id))
            if row is None:
                raise AppError(
                    status_code=401,
                    code="MCP_SA_INVALID",
                    message="MCP service account credential is invalid",
                )
            expected_digest = _hash_secret(row.secret_salt, bearer_token.strip())
            if not hmac.compare_digest(expected_digest, row.secret_hash):
                raise AppError(
                    status_code=401,
                    code="MCP_SA_INVALID",
                    message="MCP service account credential is invalid",
                )
            if row.revoked_at is not None:
                raise AppError(
                    status_code=401,
                    code="MCP_SA_REVOKED",
                    message="MCP service account has been revoked",
                )
            if _as_utc(row.expires_at) <= ts:
                raise AppError(
                    status_code=401,
                    code="MCP_SA_EXPIRED",
                    message="MCP service account has expired",
                )
            if row.project_id != cleaned_project:
                raise AppError(
                    status_code=403,
                    code="MCP_SA_PROJECT_MISMATCH",
                    message=(
                        f"Service account is bound to '{row.project_id}' "
                        f"and cannot access '{cleaned_project}'"
                    ),
                )

            proj = session.scalar(select(Project).where(Project.project_id == row.project_id))
            if proj is None or proj.status != "active":
                raise AppError(
                    status_code=403,
                    code="MCP_SA_PROJECT_INACTIVE",
                    message=f"Project '{row.project_id}' is archived or unavailable",
                )

            owner = session.scalar(select(IamUser).where(IamUser.user_id == row.owner_user_id))
            if owner is None or owner.status != "active":
                raise AppError(
                    status_code=403,
                    code="MCP_SA_OWNER_INACTIVE",
                    message="Service account owner account is disabled or unavailable",
                )

            plat_role = session.scalar(select(IamRole).where(IamRole.role_id == owner.role_id))
            if plat_role is None or not plat_role.enabled:
                raise AppError(
                    status_code=403,
                    code="MCP_SA_PERMISSION_DOWNGRADED",
                    message="Service account owner role is disabled or missing",
                )
            plat_perms = _parse_permissions(plat_role.permissions_json)
            if "admin:platform" in plat_perms:
                current_effective = plat_perms
            else:
                membership = session.scalar(
                    select(ProjectMember).where(
                        ProjectMember.project_id == row.project_id,
                        ProjectMember.user_id == owner.user_id,
                    )
                )
                if membership is None:
                    raise AppError(
                        status_code=403,
                        code="MCP_SA_PERMISSION_DOWNGRADED",
                        message="Service account owner is no longer a member of the bound project",
                    )
                proj_role = session.scalar(
                    select(IamRole).where(IamRole.role_id == membership.role_id)
                )
                if proj_role is None or not proj_role.enabled:
                    raise AppError(
                        status_code=403,
                        code="MCP_SA_PERMISSION_DOWNGRADED",
                        message="Service account owner project role is disabled or missing",
                    )
                current_effective = compute_effective_project_permissions(
                    plat_perms,
                    _parse_permissions(proj_role.permissions_json),
                )

            spec = _SCOPE_SPECS.get(row.scope)
            stored_required = _parse_permissions(row.required_permissions_json)
            current_set = set(current_effective)
            if (
                spec is None
                or not set(spec.required_permissions).issubset(current_set)
                or not set(stored_required).issubset(current_set)
            ):
                raise AppError(
                    status_code=403,
                    code="MCP_SA_PERMISSION_DOWNGRADED",
                    message=(
                        "Service account owner permissions have been downgraded below the SA scope"
                    ),
                )

            if required_scope is not None and required_scope not in spec.covered_scopes:
                raise AppError(
                    status_code=403,
                    code="MCP_SA_SCOPE_INSUFFICIENT",
                    message=(
                        f"Service account scope '{row.scope}' does not permit '{required_scope}'"
                    ),
                )

            allowed_sa_perms = [p for p in stored_required if p in current_set]
            if required_permission is not None and required_permission not in allowed_sa_perms:
                raise AppError(
                    status_code=403,
                    code="MCP_SA_SCOPE_INSUFFICIENT",
                    message=(
                        f"Service account scope '{row.scope}' "
                        f"lacks permission '{required_permission}'"
                    ),
                )

            effective_scope = required_scope or row.scope
            if effective_scope == "knowledge_and_query":
                if proj.project_type != "warehouse":
                    raise AppError(
                        status_code=422,
                        code="PROJECT_NO_WAREHOUSE_ZONE",
                        message=(
                            f"Project '{proj.project_id}' is knowledge_only "
                            "and forbids warehouse queries"
                        ),
                    )
                if not _has_user_dtb_dev_key(session, owner.user_id):
                    raise AppError(
                        status_code=412,
                        code="CREDENTIAL_DTB_KEY_MISSING",
                        message="Owner personal DTB Dev Key is not bound for query execution",
                    )

            row.last_used_at = ts
            row.updated_at = ts
            session.commit()

            return VerifiedMcpServiceAccount(
                sa_id=row.sa_id,
                client_id=row.client_id,
                owner_user_id=owner.user_id,
                owner_username=owner.username,
                project_id=proj.project_id,
                project_type=proj.project_type,
                scope=row.scope,
                effective_permissions=allowed_sa_perms,
                expires_at_utc=_format_utc(row.expires_at),
                last_used_at_utc=_format_utc(ts),
            )
    except SQLAlchemyError as exc:
        raise AppError(
            status_code=503,
            code="SERVICE_NOT_READY",
            message="Database dependency unavailable while verifying service account",
        ) from exc
