"""Identity, administrator bootstrap, session lifecycle, and audit use cases."""

import json
import re
from datetime import datetime, timedelta
from hashlib import sha256
from typing import Literal, Never
from uuid import uuid4

from pydantic import BaseModel, Field, field_validator
from sqlalchemy import Engine, bindparam, select, true, update
from sqlalchemy.orm import Session

from semantica_agent.config import Settings
from semantica_agent.core.envelope import as_utc as _as_utc
from semantica_agent.core.envelope import format_utc as _format_utc
from semantica_agent.core.envelope import project_row, strip_text
from semantica_agent.core.envelope import utc_now as _utc_now
from semantica_agent.core.errors import AppError
from semantica_agent.core.request_context import current_request_id
from semantica_agent.db.engine import (
    begin_read_snapshot,
    begin_sqlite_write,
    database_session,
    insert_if_absent,
    lock_write_scope,
)
from semantica_agent.modules.iam.authz import compute_effective_project_permissions
from semantica_agent.modules.iam.models import AuthAuditLog, AuthSession, IamRole, IamUser
from semantica_agent.modules.iam.permissions import BUILTIN_ROLES
from semantica_agent.modules.iam.security import (
    decode_and_verify_session_jwt,
    hash_password,
    issue_session_jwt,
    validate_admin_password_strength,
    verify_password,
)
from semantica_agent.modules.projects.models import Project, ProjectMember

_USERNAME_PATTERN = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{2,63}$")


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

    _strip_username = field_validator("username", mode="before")(strip_text)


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
    # Individual IDs fit the column, but compound labels (e.g. name + version)
    # can exceed VARCHAR(64). Keep short codes and structured identifiers intact.
    if reason_code and len(reason_code) > 64:
        reason_code = reason_code[:47] + "~" + sha256(reason_code.encode()).hexdigest()[:16]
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


def record_actor_audit(session: Session, actor: SessionData, **fields) -> None:
    """Record an action preserving all three parts of the authenticated identity."""
    _record_audit(
        session,
        actor_user_id=actor.user.user_id,
        actor_username=actor.user.username,
        session_id=actor.session_id,
        **fields,
    )


def lock_membership_writes(session: Session) -> None:
    # The two grant APIs replace overlapping sets by user and by project.
    # Serialize these infrequent writes before either reads the existing set.
    lock_write_scope(session, "semantica", "memberships")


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
    with database_session(engine) as session:
        builtin = select(IamRole.role_id).where(IamRole.role_id.in_(BUILTIN_ROLES))
        existing = set(session.scalars(builtin))
        missing = [
            dict(
                role_id=rid,
                name=meta["name"],
                description=meta["description"],
                permissions_json=json.dumps(meta["permissions"], ensure_ascii=False),
                is_builtin=True,
                enabled=True,
                created_at=ts,
                updated_at=ts,
            )
            for rid, meta in BUILTIN_ROLES.items()
            if rid not in existing
        ]
        if missing:
            insert_if_absent(session, IamRole, "role_id", missing)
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
        raise AppError.invalid(
            "VALIDATION_ERROR",
            "Username must be 3-64 alphanumeric/dot/underscore/hyphen characters",
        )
    validate_admin_password_strength(password)
    ts = _utc_now(now)
    ensure_builtin_roles(engine, now=ts)

    password_digest = hash_password(password)
    with database_session(engine) as session:
        lock_membership_writes(session)
        existing_by_name = session.scalar(
            select(IamUser).where(IamUser.username == cleaned_username).with_for_update()
        )
        if existing_by_name is not None:
            if not reset_password:
                raise AppError.conflict(
                    "ADMIN_ALREADY_INITIALIZED",
                    f"Administrator '{cleaned_username}' is already initialized",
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
            return project_row(AdminBootstrapResult, existing_by_name, action="password_reset")

        existing_admin = session.scalar(
            select(IamUser.user_id).where(IamUser.role_id == "admin").limit(1)
        )
        if existing_admin is not None and not reset_password:
            raise AppError.conflict(
                "ADMIN_ALREADY_INITIALIZED", "An administrator account already exists"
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
        return project_row(AdminBootstrapResult, user, action="initialized")


def finish_login(
    session: Session,
    settings: Settings,
    user: IamUser,
    role: IamRole,
    *,
    method: Literal["password", "dingtalk"],
    request_id: str,
    ts: datetime,
) -> AdminLoginData:
    """Commit a verified admission and its audit before issuing the response."""
    is_password_login = method == "password"
    suffix_length = 12 if is_password_login else 16
    session_id = "sess_" + uuid4().hex[:suffix_length]
    expires_at = ts + timedelta(seconds=settings.session_ttl_seconds)
    session.add(
        AuthSession(
            session_id=session_id,
            user_id=user.user_id,
            auth_method=method,
            issued_at=ts,
            expires_at=expires_at,
            revoked_at=None,
            revoke_reason=None,
        )
    )
    _record_audit(
        session,
        action="admin_login" if is_password_login else "dingtalk_login",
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
        user=project_row(
            SessionUser,
            user,
            role_id=role.role_id,
            role_name=role.name,
            permissions=_parse_permissions(role.permissions_json),
        ),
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
    with database_session(
        engine, "Database dependency unavailable during authentication"
    ) as session:
        # Session issuance and account updates must agree on their commit order.
        begin_sqlite_write(session)
        user = session.scalar(
            select(IamUser)
            .filter_by(username=payload.username, auth_method="password")
            .with_for_update(read=True)
        )
        ts = _utc_now(now)

        def reject(status: int, code: str, message: str) -> Never:
            _record_audit(
                session,
                action="admin_login",
                outcome="failed" if code == "AUTH_INVALID_CREDENTIALS" else "denied",
                request_id=request_id,
                now=ts,
                actor_user_id=user.user_id if user else None,
                actor_username=payload.username,
                reason_code=code,
            )
            session.commit()
            raise AppError(status_code=status, code=code, message=message)

        if user is None or not verify_password(payload.password, user.password_hash):
            reject(401, "AUTH_INVALID_CREDENTIALS", "Invalid username or password")
        if user.status == "pending":
            reject(403, "IAM_USER_PENDING_GRANT", "User account is pending administrator approval")
        if user.status != "active":
            reject(401, "AUTH_TOKEN_EXPIRED", "User account is disabled")
        role = session.get(IamRole, user.role_id)
        if role is None or not role.enabled:
            reject(403, "IAM_PERMISSION_DENIED", "Assigned role is disabled or missing")

        return finish_login(
            session, settings, user, role, method="password", request_id=request_id, ts=ts
        )


SessionView = Literal["platform", "permissions", "projects", "profile"]

# Project just the live identity. A caller's ORM cache may predate a revocation.
_IDENTITY = (
    select(
        IamUser.user_id,
        IamUser.username,
        IamUser.display_name,
        IamUser.auth_method,
        IamUser.status.label("user_status"),
        IamRole.role_id,
        IamRole.name.label("role_name"),
        IamRole.permissions_json,
        IamRole.enabled,
    )
    .select_from(IamUser)
    .outerjoin(IamRole, IamRole.role_id == IamUser.role_id)
    .where(IamUser.user_id == bindparam("uid"))
)
_SESSION = (
    _IDENTITY.add_columns(AuthSession.expires_at)
    .join(AuthSession, AuthSession.user_id == IamUser.user_id)
    .where(AuthSession.session_id == bindparam("sid"), AuthSession.revoked_at.is_(None))
)
_PROJECTS = select(
    Project.project_id,
    Project.name,
    Project.project_type.label("type"),
    Project.status,
    Project.default_dialect,
    Project.storage_backend,
)
_GRANTS = (
    select(
        ProjectMember.project_id,
        IamRole.role_id.label("project_role_id"),
        IamRole.permissions_json.label("project_permissions"),
    )
    .join(IamRole, IamRole.role_id == ProjectMember.role_id)
    .where(ProjectMember.user_id == bindparam("uid"), IamRole.enabled.is_(True))
    .subquery()
)
_MEMBERSHIPS = _PROJECTS.add_columns(_GRANTS.c.project_role_id, _GRANTS.c.project_permissions)
_MEMBER_PROJECTS = _MEMBERSHIPS.join(_GRANTS, _GRANTS.c.project_id == Project.project_id)
_ALL_PROJECTS = _MEMBERSHIPS.outerjoin(_GRANTS, _GRANTS.c.project_id == Project.project_id)


def _with_grants(identity, projects):
    grants = projects.subquery()
    # Keep the user even when the project is absent or its role has been disabled.
    return identity.add_columns(grants).outerjoin(grants, true())


_SCOPED = _MEMBER_PROJECTS.where(Project.project_id == bindparam("pid"))
_SCOPED_SESSION = _with_grants(_SESSION, _SCOPED)
_SCOPED_JOB = _with_grants(_IDENTITY, _SCOPED)
_MEMBER_JOB = _with_grants(_IDENTITY, _MEMBER_PROJECTS)
_ADMIN_JOB = _with_grants(_IDENTITY, _ALL_PROJECTS).order_by("project_id")


def _current_user(row) -> SessionUser:
    if row is None or row.user_status == "disabled":
        raise AppError.unauthorized("AUTH_TOKEN_EXPIRED", "User account is unavailable")
    if row.user_status == "pending":
        raise AppError.forbidden(
            "IAM_USER_PENDING_GRANT", "User account is pending administrator approval"
        )
    if not row.enabled:
        raise AppError.forbidden("IAM_PERMISSION_DENIED", "Assigned role is disabled or missing")
    return project_row(
        SessionUser,
        row,
        status=row.user_status,
        permissions=_parse_permissions(row.permissions_json),
    )


def _authorized_projects(user: SessionUser, rows) -> list[dict[str, object]]:
    admin = "admin:platform" in user.permissions
    items = []
    # Each role normally appears on many projects. Reuse its intersection within this read only.
    effective = {}
    for row in rows:
        if row.project_id is None:
            continue
        role_id = user.role_id if admin else row.project_role_id
        if role_id is None:
            continue
        if role_id not in effective:
            effective[role_id] = (
                user.permissions
                if admin
                else compute_effective_project_permissions(
                    user.permissions, _parse_permissions(row.project_permissions)
                )
            )
        if effective[role_id]:
            items.append(
                dict(
                    project_id=row.project_id,
                    name=row.name,
                    type=row.type,
                    status=row.status,
                    default_dialect=row.default_dialect,
                    storage_backend=row.storage_backend,
                    project_role_id=role_id,
                    effective_permissions=list(effective[role_id]),
                )
            )
    if not admin:
        # Member order is independent of database collation.
        items.sort(key=lambda item: item["project_id"])
    return items


def resolve_authenticated_session(
    engine: Engine,
    settings: Settings,
    token: str,
    *,
    now: datetime | None = None,
    view: SessionView = "profile",
    project_id: str | None = None,
) -> SessionData:
    """Validate a live session, loading the project catalog and binding status only as needed."""
    ts = _utc_now(now)
    claims = decode_and_verify_session_jwt(token, secret=settings.auth_secret_key, now=ts)
    with database_session(engine, "Database dependency unavailable while verifying session") as db:
        if view in {"profile", "projects"} or (view == "permissions" and project_id is None):
            begin_read_snapshot(db)
        result = _active_session(db, claims.session_id, claims.user_id, ts, view, project_id)
        if view == "profile":
            from semantica_agent.modules.credentials.usecases import build_credential_binding_status

            result.credential_status = build_credential_binding_status(
                db, settings, user_id=result.user.user_id
            )
        return result


def _active_session(
    db: Session,
    session_id: str,
    user_id: str,
    ts: datetime,
    view: SessionView,
    project_id: str | None,
) -> SessionData:
    scoped = view == "permissions" and project_id is not None
    params = dict(sid=session_id, uid=user_id)
    stmt = _SESSION
    if scoped and "\x00" not in project_id:
        stmt = _SCOPED_SESSION
        params["pid"] = project_id
    identity = db.execute(stmt, params).one_or_none()
    if identity is None or _as_utc(identity.expires_at) <= ts:
        raise AppError.unauthorized("AUTH_TOKEN_EXPIRED", "Session has expired or been revoked")
    user = _current_user(identity)
    rows = ()
    if view != "platform":
        if "admin:platform" in user.permissions:
            if view in {"profile", "projects"}:
                rows = db.execute(_PROJECTS.order_by(Project.project_id))
        elif scoped:
            if stmt is _SCOPED_SESSION:
                rows = (identity,)
        else:
            rows = db.execute(_MEMBER_PROJECTS, params)
    return SessionData(
        session_id=session_id,
        expires_at_utc=_format_utc(identity.expires_at),
        user=user,
        authorized_projects=_authorized_projects(user, rows),
    )


def lock_grant_actor(
    db: Session,
    actor: SessionData,
    permission: str,
    *,
    project_id: str | None = None,
    now: datetime | None = None,
) -> SessionData:
    """A role, membership or session may have been revoked while this writer waited."""
    from semantica_agent.modules.iam.authz import require_permission

    lock_membership_writes(db)
    view = "platform" if permission == "admin:platform" else "permissions"
    current = _active_session(
        db, actor.session_id, actor.user.user_id, _utc_now(now), view, project_id
    )
    require_permission(current, permission, project_id=project_id)
    return current


def resolve_job_actor(
    session: Session, *, user_id: str, job_id: str, project_id: str | None = None
) -> SessionData:
    """Read both roles in one statement without changing the caller's transaction."""
    params = {"uid": user_id}
    if project_id is None:
        stmt = _MEMBER_JOB
    elif "\x00" in project_id:
        stmt = _IDENTITY
    else:
        stmt = _SCOPED_JOB
        params["pid"] = project_id
    rows = session.execute(stmt, params).all()
    user = _current_user(rows[0] if rows else None)
    if "admin:platform" in user.permissions and project_id is None:
        # Re-read the identity together with the entire catalog. If access changed
        # between statements, only the second snapshot determines the result.
        rows = session.execute(_ADMIN_JOB, params).all()
        user = _current_user(rows[0] if rows else None)
    elif stmt is _IDENTITY or "admin:platform" in user.permissions:
        rows = ()
    return SessionData(
        session_id=job_id,
        expires_at_utc="",
        user=user,
        authorized_projects=_authorized_projects(user, rows),
    )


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
    current = resolve_authenticated_session(engine, settings, token, now=ts, view="platform")
    with database_session(engine) as session:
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
    session: Session,
    user_id: str,
    *,
    reason: str,
    request_id: str,
    now: datetime | None = None,
) -> int:
    """Revoke sessions within the account status transaction."""
    ts = _utc_now(now)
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
    return int(res.rowcount or 0)
