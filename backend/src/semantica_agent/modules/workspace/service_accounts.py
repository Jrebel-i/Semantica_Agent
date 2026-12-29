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
from sqlalchemy import Engine, case, func, select
from sqlalchemy.exc import IntegrityError

from semantica_agent.core.envelope import page_count, project_row, strip_text
from semantica_agent.core.errors import AppError
from semantica_agent.core.request_context import generate_request_id
from semantica_agent.db.engine import (
    begin_read_snapshot,
    begin_sqlite_write,
    database_session,
)
from semantica_agent.db.search import literal_page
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
    record_actor_audit,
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


def _dtb_key(user_id: str):
    return select(Credential.credential_id).filter_by(
        owner_type="user", owner_id=user_id, purpose=PURPOSE_USER_DTB_DEV_KEY
    )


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
    allow_interaction_upload: bool
    allow_knowledge_contributions: bool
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
    total_pages: int
    issuable_projects: list[IssuableProjectOption] = Field(default_factory=list)


class CreateServiceAccountInput(BaseModel):
    """Payload for POST /api/v1/me/service-accounts."""

    project_id: str = Field(min_length=2, max_length=64)
    name_suffix: str = Field(min_length=1, max_length=32)
    scope: str = Field(min_length=1, max_length=64)
    expires_days: int = Field(default=90, ge=1, le=365)
    allow_interaction_upload: bool = Field(default=False, strict=True)
    allow_knowledge_contributions: bool = Field(default=False, strict=True)

    _normalize = field_validator("project_id", "name_suffix", "scope", mode="before")(strip_text)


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
    require_knowledge_contributions: bool = Field(default=False, strict=True)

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
    allow_interaction_upload: bool = False
    allow_knowledge_contributions: bool = False
    effective_permissions: list[str]
    expires_at_utc: str
    last_used_at_utc: str


def _scope_label(scope: str) -> str:
    spec = _SCOPE_SPECS.get(scope)
    return spec.label if spec else scope


def _serialize_sa_item(
    row: McpServiceAccount,
    *,
    owner_username: str,
    project_name: str,
    project_type: str,
    ts: datetime,
) -> ServiceAccountItem:
    return project_row(
        ServiceAccountItem,
        row,
        owner_username=owner_username,
        project_name=project_name,
        project_type=project_type,
        scope_label=_scope_label(row.scope),
        required_permissions=_parse_permissions(row.required_permissions_json),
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
        for spec in _SCOPE_SPECS.values():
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


def _account_session(engine: Engine, operation: str):
    return database_session(engine, f"Database dependency unavailable while {operation}")


def _check_scope(session, spec: _ScopeSpec, pid: str, kind: str, uid: str, *, issuing: bool):
    if spec.requires_warehouse and kind != "warehouse":
        reason = "does not support" if issuing else "forbids"
        raise AppError.invalid(
            "PROJECT_NO_WAREHOUSE_ZONE",
            f"Project '{pid}' is knowledge_only and {reason} warehouse queries",
        )
    if spec.requires_dtb_key and session.scalar(_dtb_key(uid)) is None:
        raise AppError.precondition_failed(
            "CREDENTIAL_DTB_KEY_MISSING",
            "Personal DTB Dev Key must be bound before issuing 'knowledge_and_query' SA"
            if issuing
            else "Owner personal DTB Dev Key is not bound for query execution",
        )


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
    page, page_size = max(1, page), min(max(1, page_size), 100)
    start = (page - 1) * page_size
    needle = (search or "").strip().lower()
    project_id = (project_id or "").strip()
    account = McpServiceAccount
    filters = [account.owner_user_id == actor.user.user_id]
    if project_id:
        # An impossible project ID must still yield an empty page. PostgreSQL cannot bind NUL.
        filters.append("\x00" not in project_id and account.project_id == project_id)
    if status == "revoked":
        filters.append(account.revoked_at.is_not(None))
    elif status in ("active", "expired"):
        filters.extend(
            (
                account.revoked_at.is_(None),
                account.expires_at > ts if status == "active" else account.expires_at <= ts,
            )
        )
    elif status != "all":
        filters.append(False)

    project_name = func.coalesce(Project.name, account.project_id)
    query = (
        select(account, project_name, func.coalesce(Project.project_type, "warehouse"))
        .outerjoin(Project, Project.project_id == account.project_id)
        .where(*filters)
        .order_by(account.created_at.desc(), account.sa_id.desc())
    )
    with _account_session(engine, "listing service accounts") as session:
        begin_read_snapshot(session)
        credential = _dtb_key(actor.user.user_id)
        if needle:
            has_dtb = session.scalar(credential) is not None
            label = case(
                *((account.scope == key, spec.label) for key, spec in _SCOPE_SPECS.items()),
                else_=account.scope,
            )
            text = account.client_id + " " + account.project_id + " " + project_name + " " + label
            total, query = literal_page(
                session, query, account.sa_id, start, page_size, needle, text
            )
        else:
            total, has_dtb = session.execute(
                select(func.count(), credential.exists()).select_from(account).where(*filters)
            ).one()
            query = query.offset(start).limit(page_size)
        rows = session.execute(query).all() if start < total else []

    return ServiceAccountListData(
        items=[
            _serialize_sa_item(
                row,
                owner_username=actor.user.username,
                project_name=name,
                project_type=kind,
                ts=ts,
            )
            for row, name, kind in rows
        ],
        total=total,
        page=page,
        page_size=page_size,
        total_pages=page_count(total, page_size),
        issuable_projects=_build_issuable_projects(actor, has_dtb_dev_key=has_dtb),
    )


def _account_audit(
    session, row: McpServiceAccount, actor: SessionData, request_id: str, ts: datetime, action: str
):
    """Project and SA IDs have dedicated columns. Keep the scope and grant within 64 chars."""
    grant = json.dumps(row.allow_knowledge_contributions)
    record_actor_audit(
        session,
        actor,
        action=action,
        outcome="success",
        request_id=request_id,
        now=ts,
        reason_code=f"scope={row.scope};allow_knowledge_contributions={grant}",
        project_id=row.project_id,
        target_id=row.sa_id,
    )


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
        raise AppError.invalid(
            "VALIDATION_ERROR", "Service account suffix must match ^[a-zA-Z0-9][a-zA-Z0-9_-]{0,31}$"
        )

    if payload.scope not in _SCOPE_SPECS:
        if payload.scope in ALL_PERMISSIONS:
            raise AppError.forbidden(
                "IAM_PRIVILEGE_ESCALATION_DENIED",
                f"Service account scope cannot escalate to '{payload.scope}'",
            )
        raise AppError.invalid(
            "VALIDATION_ERROR", f"Unsupported service account scope '{payload.scope}'"
        )
    spec = _SCOPE_SPECS[payload.scope]

    ts = _utc_now(now)
    expires_at = ts + timedelta(days=payload.expires_days)
    sa_id = f"sa_{uuid4().hex[:12]}"
    plaintext_secret = f"{_TOKEN_PREFIX}{sa_id}.{secrets.token_urlsafe(32)}"
    secret_salt = secrets.token_hex(16)

    with _account_session(engine, "creating service account") as session:
        proj = session.get(Project, payload.project_id)
        if proj is None:
            raise AppError.not_found(
                "PROJECT_NOT_FOUND", f"Project '{payload.project_id}' was not found"
            )
        if proj.status != "active":
            raise AppError.conflict(
                "PROJECT_ARCHIVED",
                f"Cannot issue service account for non-active project '{proj.project_id}'",
            )

        effective_perms = set(get_project_effective_permissions(actor, proj.project_id))
        if not effective_perms:
            raise AppError.forbidden(
                "IAM_PERMISSION_DENIED", f"User lacks access to project '{proj.project_id}'"
            )
        missing_perms = [p for p in spec.required_permissions if p not in effective_perms]
        if missing_perms:
            raise AppError.forbidden(
                "IAM_PRIVILEGE_ESCALATION_DENIED",
                f"Caller lacks effective permissions {missing_perms} on "
                f"'{proj.project_id}' required for scope '{spec.code}'",
            )

        _check_scope(
            session, spec, proj.project_id, proj.project_type, actor.user.user_id, issuing=True
        )

        client_id = f"sa_{proj.project_id}_{actor.user.username}_{payload.name_suffix}"
        row = McpServiceAccount(
            sa_id=sa_id,
            owner_user_id=actor.user.user_id,
            project_id=proj.project_id,
            client_id=client_id,
            name_suffix=payload.name_suffix,
            scope=spec.code,
            allow_knowledge_contributions=payload.allow_knowledge_contributions,
            allow_interaction_upload=payload.allow_interaction_upload,
            required_permissions_json=json.dumps(list(spec.required_permissions)),
            secret_prefix=_mask_sa_secret(plaintext_secret),
            secret_salt=secret_salt,
            secret_hash=_hash_secret(secret_salt, plaintext_secret),
            expires_at=expires_at,
            created_at=ts,
            updated_at=ts,
        )
        session.add(row)
        _account_audit(session, row, actor, request_id, ts, "mcp_sa_created")
        if row.allow_interaction_upload:
            record_actor_audit(
                session,
                actor,
                action="mcp_sa_trace_granted",
                outcome="success",
                request_id=request_id,
                now=ts,
                project_id=row.project_id,
                target_id=row.sa_id,
            )
        try:
            session.commit()
        except IntegrityError:
            session.rollback()
            if (
                session.scalar(
                    select(McpServiceAccount.sa_id).where(McpServiceAccount.client_id == client_id)
                )
                is None
            ):
                raise
            raise AppError.conflict(
                "SA_NAME_CONFLICT", f"Service account '{client_id}' already exists"
            ) from None
        serialized = _serialize_sa_item(
            row,
            owner_username=actor.user.username,
            project_name=proj.name,
            project_type=proj.project_type,
            ts=ts,
        )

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
    with _account_session(engine, "revoking service account") as session:
        begin_sqlite_write(session)
        row = session.scalar(
            select(McpServiceAccount)
            .filter_by(sa_id=sa_id, owner_user_id=actor.user.user_id)
            .with_for_update()
        )
        if row is None:
            raise AppError.not_found("SA_NOT_FOUND", f"Service account '{sa_id}' was not found")
        already_revoked = row.revoked_at is not None
        if not already_revoked:
            row.revoked_at = ts
            row.revoke_reason = "owner_revoked"
            row.updated_at = ts
            _account_audit(session, row, actor, request_id, ts, "mcp_sa_revoked")
            session.commit()
        effective_revoked_at = _format_utc(row.revoked_at or ts)
        return RevokeServiceAccountData(
            sa_id=row.sa_id,
            client_id=row.client_id,
            project_id=row.project_id,
            revoked_at_utc=effective_revoked_at,
            already_revoked=already_revoked,
        )


# Read the account and its current roles in one snapshot. Missing joins are
# distinguished below so each caller continues to receive the original error.
_project_role = select(IamRole.role_id, IamRole.enabled, IamRole.permissions_json).subquery()
_ACCOUNT_ACCESS = (
    select(
        McpServiceAccount,
        Project.project_type,
        Project.status.label("project_status"),
        IamUser.username,
        IamUser.status.label("user_status"),
        IamRole.enabled,
        IamRole.permissions_json,
        ProjectMember.user_id.label("member_id"),
        _project_role.c.enabled.label("project_role_enabled"),
        _project_role.c.permissions_json.label("project_permissions"),
    )
    .select_from(McpServiceAccount)
    .outerjoin(Project, Project.project_id == McpServiceAccount.project_id)
    .outerjoin(IamUser, IamUser.user_id == McpServiceAccount.owner_user_id)
    .outerjoin(IamRole, IamRole.role_id == IamUser.role_id)
    .outerjoin(
        ProjectMember,
        (ProjectMember.project_id == McpServiceAccount.project_id)
        & (ProjectMember.user_id == McpServiceAccount.owner_user_id),
    )
    .outerjoin(_project_role, _project_role.c.role_id == ProjectMember.role_id)
)


def verify_mcp_service_account_token(
    engine: Engine,
    *,
    project_id: str,
    bearer_token: str,
    required_scope: str | None = None,
    required_permission: str | None = None,
    require_knowledge_contributions: bool = False,
    now: datetime | None = None,
) -> VerifiedMcpServiceAccount:
    """Authenticate an MCP SA token against expiry, revocation, project binding, and RBAC."""
    sa_id = _parse_sa_token(bearer_token)
    if sa_id is None:
        raise AppError.unauthorized(
            "MCP_SA_INVALID", "Invalid MCP service account credential format"
        )
    ts = _utc_now(now)
    cleaned_project = project_id.strip()

    with _account_session(engine, "verifying service account") as session:
        access = session.execute(
            _ACCOUNT_ACCESS.where(McpServiceAccount.sa_id == sa_id)
        ).one_or_none()
        row = access[0] if access else None
        if row is None or not hmac.compare_digest(
            _hash_secret(row.secret_salt, bearer_token.strip()), row.secret_hash
        ):
            raise AppError.unauthorized(
                "MCP_SA_INVALID", "MCP service account credential is invalid"
            )
        status = _compute_sa_status(row, ts)
        if status == "revoked":
            raise AppError.unauthorized("MCP_SA_REVOKED", "MCP service account has been revoked")
        if status == "expired":
            raise AppError.unauthorized("MCP_SA_EXPIRED", "MCP service account has expired")
        if row.project_id != cleaned_project:
            raise AppError.forbidden(
                "MCP_SA_PROJECT_MISMATCH",
                f"Service account is bound to '{row.project_id}' "
                f"and cannot access '{cleaned_project}'",
            )

        if access.project_status != "active":
            raise AppError.forbidden(
                "MCP_SA_PROJECT_INACTIVE", f"Project '{row.project_id}' is archived or unavailable"
            )

        if access.user_status != "active":
            raise AppError.forbidden(
                "MCP_SA_OWNER_INACTIVE", "Service account owner account is disabled or unavailable"
            )

        if not access.enabled:
            raise AppError.forbidden(
                "MCP_SA_PERMISSION_DOWNGRADED", "Service account owner role is disabled or missing"
            )
        plat_perms = _parse_permissions(access.permissions_json)
        if "admin:platform" in plat_perms:
            current_effective = plat_perms
        else:
            if access.member_id is None:
                raise AppError.forbidden(
                    "MCP_SA_PERMISSION_DOWNGRADED",
                    "Service account owner is no longer a member of the bound project",
                )
            if not access.project_role_enabled:
                raise AppError.forbidden(
                    "MCP_SA_PERMISSION_DOWNGRADED",
                    "Service account owner project role is disabled or missing",
                )
            current_effective = compute_effective_project_permissions(
                plat_perms,
                _parse_permissions(access.project_permissions),
            )

        spec = _SCOPE_SPECS.get(row.scope)
        stored_required = _parse_permissions(row.required_permissions_json)
        current_set = set(current_effective)
        if (
            spec is None
            or not current_set.issuperset(spec.required_permissions)
            or not current_set.issuperset(stored_required)
        ):
            raise AppError.forbidden(
                "MCP_SA_PERMISSION_DOWNGRADED",
                "Service account owner permissions have been downgraded below the SA scope",
            )

        if required_scope is not None and required_scope not in spec.covered_scopes:
            raise AppError.forbidden(
                "MCP_SA_SCOPE_INSUFFICIENT",
                f"Service account scope '{row.scope}' does not permit '{required_scope}'",
            )

        if required_permission is not None and required_permission not in stored_required:
            raise AppError.forbidden(
                "MCP_SA_SCOPE_INSUFFICIENT",
                f"Service account scope '{row.scope}' lacks permission '{required_permission}'",
            )

        _check_scope(
            session,
            _SCOPE_SPECS[required_scope or row.scope],
            row.project_id,
            access.project_type,
            row.owner_user_id,
            issuing=False,
        )

        if require_knowledge_contributions and not row.allow_knowledge_contributions:
            error = AppError.forbidden(
                "MCP_CONTRIBUTIONS_DISABLED", "当前服务账号未授权知识纠错与补充能力"
            )
            _record_audit(
                session,
                action="mcp_sa_contributions_denied",
                outcome="denied",
                reason_code=error.code,
                request_id=generate_request_id(),
                actor_user_id=row.owner_user_id,
                actor_username=access.username,
                project_id=row.project_id,
                target_id=row.sa_id,
                now=ts,
            )
            session.commit()
            raise error

        row.last_used_at = ts
        row.updated_at = ts
        session.commit()

        return project_row(
            VerifiedMcpServiceAccount,
            row,
            owner_username=access.username,
            project_type=access.project_type,
            effective_permissions=stored_required,
            expires_at_utc=_format_utc(row.expires_at),
            last_used_at_utc=_format_utc(ts),
        )
