"""Identity, administrator bootstrap, session lifecycle, and audit use cases."""

import json
import re
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from pydantic import BaseModel, Field, field_validator
from sqlalchemy import Engine, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from semantica_agent.config import Settings
from semantica_agent.core.errors import AppError
from semantica_agent.core.request_context import current_request_id
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.iam.models import AuthAuditLog, AuthSession, IamRole, IamUser
from semantica_agent.modules.iam.permissions import BUILTIN_ROLES
from semantica_agent.modules.iam.security import (
    decode_and_verify_session_jwt,
    hash_password,
    issue_session_jwt,
    validate_admin_password_strength,
    verify_password,
)

_USERNAME_PATTERN = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{2,63}$")


def _utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(UTC)
    if now.tzinfo is None:
        return now.replace(tzinfo=UTC)
    return now.astimezone(UTC)


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _format_utc(dt: datetime) -> str:
    return _as_utc(dt).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_permissions(raw_json: str) -> list[str]:
    try:
        parsed = json.loads(raw_json)
        if isinstance(parsed, list):
            return [str(item) for item in parsed]
    except json.JSONDecodeError:
        pass
    return []


class CredentialBindingStatus(BaseModel):
    """Sanitized personal credential readiness summary inside /auth/session."""

    litellm_sk_bound: bool = False
    litellm_sk_masked: str | None = None
    litellm_base_url: str | None = None
    dtb_dev_key_bound: bool = False
    dtb_dev_key_masked: str | None = None


class SessionUser(BaseModel):
    """Authenticated user identity and effective RBAC permissions."""

    user_id: str
    username: str
    display_name: str
    auth_method: str
    status: str
    role_id: str
    role_name: str
    permissions: list[str]


class AdminLoginInput(BaseModel):
    """Payload for POST /api/v1/auth/admin/login."""

    username: str = Field(min_length=3, max_length=64)
    password: str = Field(min_length=1, max_length=256)

    @field_validator("username", mode="before")
    @classmethod
    def _strip_username(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip()
        return value


class AdminLoginData(BaseModel):
    """Response payload for POST /api/v1/auth/admin/login."""

    access_token: str
    token_type: str = "Bearer"
    expires_in: int
    expires_at_utc: str
    session_id: str
    user: SessionUser


class SessionData(BaseModel):
    """Response payload for GET /api/v1/auth/session."""

    session_id: str
    expires_at_utc: str
    user: SessionUser
    authorized_projects: list[dict[str, object]] = Field(default_factory=list)
    credential_status: CredentialBindingStatus = Field(default_factory=CredentialBindingStatus)


class LogoutData(BaseModel):
    """Response payload for POST /api/v1/auth/logout."""

    revoked: bool
    session_id: str


class AdminBootstrapResult(BaseModel):
    """Sanitized result returned when initializing an administrator account."""

    user_id: str
    username: str
    display_name: str
    role_id: str
    action: str


def _record_audit(
    session,  # type: ignore[no-untyped-def]
    *,
    action: str,
    outcome: str,
    request_id: str,
    now: datetime,
    actor_user_id: str | None = None,
    actor_username: str | None = None,
    session_id: str | None = None,
    reason_code: str | None = None,
    category: str | None = None,
    project_id: str | None = None,
    target_id: str | None = None,
    release_id: str | None = None,
) -> None:
    if category is None and action.startswith(
        (
            "admin_",
            "role_",
            "dingtalk_",
            "session_",
            "sessions_",
            "credential_",
            "mcp_sa_",
            "project_member",
            "user_grant_",
            "audit_",
            "login",
        )
    ):
        category = "iam"
    session.add(
        AuthAuditLog(
            category=category or "other",
            project_id=project_id,
            target_id=target_id,
            release_id=release_id,
            audit_id=f"aud_{uuid4().hex[:12]}",
            action=action,
            actor_user_id=actor_user_id,
            actor_username=actor_username,
            session_id=session_id,
            outcome=outcome,
            reason_code=reason_code,
            request_id=request_id
            if category == "query"
            else current_request_id.get() or request_id,
            created_at=now,
        )
    )


def lock_membership_writes(session):
    # The two grant APIs replace overlapping sets by user and by project.
    # Serialize these infrequent writes before either reads the existing set.
    if session.get_bind().dialect.name == "sqlite":
        session.connection().exec_driver_sql("BEGIN IMMEDIATE")
    else:
        session.connection().exec_driver_sql(
            "SELECT pg_advisory_xact_lock(hashtext('semantica'),hashtext('memberships'))"
        )


def audit_membership(
    session,
    actor: SessionData,
    request_id: str,
    now: datetime,
    project_id: str,
    user_id: str,
    before: str | None,
    after: str | None,
) -> None:
    if before == after:
        return
    action = (
        "project_member_revoked"
        if after is None
        else ("project_member_granted" if before is None else "project_member_role_changed")
    )
    _record_audit(
        session,
        action=action,
        outcome="success",
        request_id=request_id,
        now=now,
        actor_user_id=actor.user.user_id,
        project_id=project_id,
        target_id=user_id,
    )


def ensure_builtin_roles(engine: Engine, *, now: datetime | None = None) -> None:
    """Idempotently seed the 4 built-in RBAC roles without creating any default user."""
    ts = _utc_now(now)
    session_factory = create_session_factory(engine)
    with session_factory() as session:
        existing_ids = set(session.scalars(select(IamRole.role_id)).all())
        added = False
        for role_id, meta in BUILTIN_ROLES.items():
            if role_id in existing_ids:
                continue
            session.add(
                IamRole(
                    role_id=role_id,
                    name=str(meta["name"]),
                    description=str(meta["description"]),
                    permissions_json=json.dumps(meta["permissions"], ensure_ascii=False),
                    is_builtin=True,
                    enabled=True,
                    created_at=ts,
                    updated_at=ts,
                )
            )
            added = True
        if added:
            session.commit()


def bootstrap_admin_user(
    engine: Engine,
    *,
    username: str,
    password: str,
    display_name: str = "Platform Admin",
    reset_password: bool = False,
    request_id: str = "cli_bootstrap",
    now: datetime | None = None,
) -> AdminBootstrapResult:
    """Create the initial administrator account with a validated non-default password."""
    cleaned_username = username.strip()
    if not _USERNAME_PATTERN.fullmatch(cleaned_username):
        raise AppError(
            status_code=422,
            code="VALIDATION_ERROR",
            message="Username must be 3-64 alphanumeric/dot/underscore/hyphen characters",
        )
    validate_admin_password_strength(password)
    ts = _utc_now(now)
    ensure_builtin_roles(engine, now=ts)

    password_digest = hash_password(password)
    session_factory = create_session_factory(engine)
    with session_factory() as session:
        existing_by_name = session.scalar(
            select(IamUser).where(IamUser.username == cleaned_username)
        )
        if existing_by_name is not None:
            if not reset_password:
                raise AppError(
                    status_code=409,
                    code="ADMIN_ALREADY_INITIALIZED",
                    message=f"Administrator '{cleaned_username}' is already initialized",
                )
            existing_by_name.password_hash = password_digest
            existing_by_name.display_name = display_name.strip() or existing_by_name.display_name
            existing_by_name.status = "active"
            existing_by_name.updated_at = ts
            session.execute(
                update(AuthSession)
                .where(
                    AuthSession.user_id == existing_by_name.user_id,
                    AuthSession.revoked_at.is_(None),
                )
                .values(revoked_at=ts, revoke_reason="password_reset")
            )
            _record_audit(
                session,
                action="admin_password_reset",
                outcome="success",
                request_id=request_id,
                now=ts,
                actor_user_id=existing_by_name.user_id,
                actor_username=existing_by_name.username,
            )
            session.commit()
            return AdminBootstrapResult(
                user_id=existing_by_name.user_id,
                username=existing_by_name.username,
                display_name=existing_by_name.display_name,
                role_id=existing_by_name.role_id,
                action="password_reset",
            )

        existing_admin = session.scalar(select(IamUser).where(IamUser.role_id == "admin"))
        if existing_admin is not None and not reset_password:
            raise AppError(
                status_code=409,
                code="ADMIN_ALREADY_INITIALIZED",
                message="An administrator account already exists",
            )

        user_id = f"usr_{uuid4().hex[:12]}"
        user = IamUser(
            user_id=user_id,
            username=cleaned_username,
            display_name=display_name.strip() or cleaned_username,
            auth_method="password",
            status="active",
            role_id="admin",
            password_hash=password_digest,
            external_subject=None,
            created_at=ts,
            updated_at=ts,
        )
        session.add(user)
        _record_audit(
            session,
            action="admin_initialized",
            outcome="success",
            request_id=request_id,
            now=ts,
            actor_user_id=user_id,
            actor_username=cleaned_username,
        )
        session.commit()
        return AdminBootstrapResult(
            user_id=user_id,
            username=cleaned_username,
            display_name=user.display_name,
            role_id="admin",
            action="initialized",
        )


def _build_session_user(user: IamUser, role: IamRole) -> SessionUser:
    return SessionUser(
        user_id=user.user_id,
        username=user.username,
        display_name=user.display_name,
        auth_method=user.auth_method,
        status=user.status,
        role_id=role.role_id,
        role_name=role.name,
        permissions=_parse_permissions(role.permissions_json),
    )


def admin_login(
    engine: Engine,
    settings: Settings,
    payload: AdminLoginInput,
    *,
    request_id: str,
    now: datetime | None = None,
) -> AdminLoginData:
    """Authenticate an administrator via username/password and create a revocable session."""
    ts = _utc_now(now)
    session_factory = create_session_factory(engine)
    try:
        with session_factory() as session:
            user = session.scalar(
                select(IamUser).where(
                    IamUser.username == payload.username,
                    IamUser.auth_method == "password",
                )
            )
            if user is None or not verify_password(payload.password, user.password_hash):
                _record_audit(
                    session,
                    action="admin_login",
                    outcome="failed",
                    request_id=request_id,
                    now=ts,
                    actor_user_id=user.user_id if user else None,
                    actor_username=payload.username,
                    reason_code="AUTH_INVALID_CREDENTIALS",
                )
                session.commit()
                raise AppError(
                    status_code=401,
                    code="AUTH_INVALID_CREDENTIALS",
                    message="Invalid username or password",
                )

            if user.status == "pending":
                _record_audit(
                    session,
                    action="admin_login",
                    outcome="denied",
                    request_id=request_id,
                    now=ts,
                    actor_user_id=user.user_id,
                    actor_username=user.username,
                    reason_code="IAM_USER_PENDING_GRANT",
                )
                session.commit()
                raise AppError(
                    status_code=403,
                    code="IAM_USER_PENDING_GRANT",
                    message="User account is pending administrator approval",
                )

            if user.status != "active":
                _record_audit(
                    session,
                    action="admin_login",
                    outcome="denied",
                    request_id=request_id,
                    now=ts,
                    actor_user_id=user.user_id,
                    actor_username=user.username,
                    reason_code="AUTH_TOKEN_EXPIRED",
                )
                session.commit()
                raise AppError(
                    status_code=401,
                    code="AUTH_TOKEN_EXPIRED",
                    message="User account is disabled",
                )

            role = session.scalar(select(IamRole).where(IamRole.role_id == user.role_id))
            if role is None or not role.enabled:
                _record_audit(
                    session,
                    action="admin_login",
                    outcome="denied",
                    request_id=request_id,
                    now=ts,
                    actor_user_id=user.user_id,
                    actor_username=user.username,
                    reason_code="IAM_PERMISSION_DENIED",
                )
                session.commit()
                raise AppError(
                    status_code=403,
                    code="IAM_PERMISSION_DENIED",
                    message="Assigned role is disabled or missing",
                )

            session_id = f"sess_{uuid4().hex[:12]}"
            expires_at = ts + timedelta(seconds=settings.session_ttl_seconds)
            session.add(
                AuthSession(
                    session_id=session_id,
                    user_id=user.user_id,
                    auth_method="password",
                    issued_at=ts,
                    expires_at=expires_at,
                    revoked_at=None,
                    revoke_reason=None,
                )
            )
            _record_audit(
                session,
                action="admin_login",
                outcome="success",
                request_id=request_id,
                now=ts,
                actor_user_id=user.user_id,
                actor_username=user.username,
                session_id=session_id,
            )
            session.commit()

            token = issue_session_jwt(
                secret=settings.auth_secret_key,
                user_id=user.user_id,
                session_id=session_id,
                issued_at=ts,
                expires_at=expires_at,
            )
            return AdminLoginData(
                access_token=token,
                token_type="Bearer",
                expires_in=settings.session_ttl_seconds,
                expires_at_utc=_format_utc(expires_at),
                session_id=session_id,
                user=_build_session_user(user, role),
            )
    except SQLAlchemyError as exc:
        raise AppError(
            status_code=503,
            code="SERVICE_NOT_READY",
            message="Database dependency unavailable during authentication",
        ) from exc


def resolve_authenticated_session(
    engine: Engine,
    settings: Settings,
    token: str,
    *,
    now: datetime | None = None,
) -> SessionData:
    """Verify JWT signature and confirm the backing server session is active and unrevoked."""
    ts = _utc_now(now)
    claims = decode_and_verify_session_jwt(token, secret=settings.auth_secret_key, now=ts)
    session_factory = create_session_factory(engine)
    try:
        with session_factory() as session:
            auth_sess = session.scalar(
                select(AuthSession).where(AuthSession.session_id == claims.session_id)
            )
            if (
                auth_sess is None
                or auth_sess.user_id != claims.user_id
                or auth_sess.revoked_at is not None
                or _as_utc(auth_sess.expires_at) <= ts
            ):
                raise AppError(
                    status_code=401,
                    code="AUTH_TOKEN_EXPIRED",
                    message="Session has expired or been revoked",
                )

            session_user, authorized_projects = _resolve_principal(session, auth_sess.user_id)
            from semantica_agent.modules.credentials.usecases import (
                build_credential_binding_status,
            )

            return SessionData(
                session_id=auth_sess.session_id,
                expires_at_utc=_format_utc(auth_sess.expires_at),
                user=session_user,
                authorized_projects=authorized_projects,
                credential_status=build_credential_binding_status(
                    session, settings, user_id=session_user.user_id
                ),
            )
    except SQLAlchemyError as exc:
        raise AppError(
            status_code=503,
            code="SERVICE_NOT_READY",
            message="Database dependency unavailable while verifying session",
        ) from exc


def resolve_job_actor(session: Session, *, user_id: str, job_id: str) -> SessionData:
    """Recheck the submitter's current grants without issuing a login session."""
    user, projects = _resolve_principal(session, user_id)
    return SessionData(
        session_id=job_id,
        expires_at_utc="",
        user=user,
        authorized_projects=projects,
    )


def _resolve_principal(
    session: Session, user_id: str
) -> tuple[SessionUser, list[dict[str, object]]]:
    user = session.scalar(select(IamUser).where(IamUser.user_id == user_id))
    if user is None or user.status == "disabled":
        raise AppError(
            status_code=401,
            code="AUTH_TOKEN_EXPIRED",
            message="User account is unavailable",
        )
    if user.status == "pending":
        raise AppError(
            status_code=403,
            code="IAM_USER_PENDING_GRANT",
            message="User account is pending administrator approval",
        )

    role = session.scalar(select(IamRole).where(IamRole.role_id == user.role_id))
    if role is None or not role.enabled:
        raise AppError(
            status_code=403,
            code="IAM_PERMISSION_DENIED",
            message="Assigned role is disabled or missing",
        )

    from semantica_agent.modules.iam.authz import compute_effective_project_permissions
    from semantica_agent.modules.projects.models import Project, ProjectMember

    session_user = _build_session_user(user, role)

    def project_summary(proj: Project, role_id: str, permissions: list[str]) -> dict[str, object]:
        return {
            "project_id": proj.project_id,
            "name": proj.name,
            "type": proj.project_type,
            "status": proj.status,
            "default_dialect": proj.default_dialect,
            "storage_backend": proj.storage_backend,
            "neo4j_db": proj.neo4j_db,
            "milvus_collection": proj.milvus_collection,
            "project_role_id": role_id,
            "effective_permissions": permissions,
        }

    authorized_projects: list[dict[str, object]] = []
    if "admin:platform" in session_user.permissions:
        proj_rows = list(session.scalars(select(Project).order_by(Project.project_id.asc())).all())
        for proj in proj_rows:
            authorized_projects.append(
                project_summary(proj, user.role_id, list(session_user.permissions))
            )
    else:
        memberships = list(
            session.scalars(
                select(ProjectMember).where(ProjectMember.user_id == user.user_id)
            ).all()
        )
        if memberships:
            role_map = {r.role_id: r for r in session.scalars(select(IamRole)).all()}
            proj_map = {
                p.project_id: p
                for p in session.scalars(
                    select(Project)
                    .where(Project.project_id.in_([m.project_id for m in memberships]))
                    .order_by(Project.project_id.asc())
                ).all()
            }
            for m in sorted(memberships, key=lambda item: item.project_id):
                proj = proj_map.get(m.project_id)
                proj_role = role_map.get(m.role_id)
                if proj is None or proj_role is None or not proj_role.enabled:
                    continue
                effective_perms = compute_effective_project_permissions(
                    session_user.permissions,
                    _parse_permissions(proj_role.permissions_json),
                )
                if not effective_perms:
                    continue
                authorized_projects.append(
                    project_summary(proj, proj_role.role_id, effective_perms)
                )

    return session_user, authorized_projects


def logout_session(
    engine: Engine,
    settings: Settings,
    token: str,
    *,
    request_id: str,
    now: datetime | None = None,
) -> LogoutData:
    """Revoke the current session immediately so the JWT can no longer be used."""
    ts = _utc_now(now)
    current = resolve_authenticated_session(engine, settings, token, now=ts)
    session_factory = create_session_factory(engine)
    with session_factory() as session:
        session.execute(
            update(AuthSession)
            .where(
                AuthSession.session_id == current.session_id,
                AuthSession.revoked_at.is_(None),
            )
            .values(revoked_at=ts, revoke_reason="user_logout")
        )
        _record_audit(
            session,
            action="session_logout",
            outcome="success",
            request_id=request_id,
            now=ts,
            actor_user_id=current.user.user_id,
            actor_username=current.user.username,
            session_id=current.session_id,
        )
        session.commit()
    return LogoutData(revoked=True, session_id=current.session_id)


def revoke_user_sessions(
    engine: Engine,
    user_id: str,
    *,
    reason: str,
    request_id: str,
    now: datetime | None = None,
) -> int:
    """Revoke all active sessions for a user account."""
    ts = _utc_now(now)
    session_factory = create_session_factory(engine)
    with session_factory() as session:
        res = session.execute(
            update(AuthSession)
            .where(AuthSession.user_id == user_id, AuthSession.revoked_at.is_(None))
            .values(revoked_at=ts, revoke_reason=reason)
        )
        _record_audit(
            session,
            action="sessions_revoked",
            outcome="success",
            request_id=request_id,
            now=ts,
            actor_user_id=user_id,
            reason_code=reason,
        )
        session.commit()
        return int(res.rowcount or 0)
