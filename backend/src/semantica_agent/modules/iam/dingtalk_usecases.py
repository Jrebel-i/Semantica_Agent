"""DingTalk SSO OAuth start, browser-bound state verification, and admission use cases."""

import hashlib
import hmac
import secrets
from datetime import datetime, timedelta
from typing import Literal
from urllib.parse import urlencode
from uuid import uuid4

from pydantic import BaseModel, Field, field_validator
from sqlalchemy import Engine, select, update
from sqlalchemy.exc import SQLAlchemyError

from semantica_agent.config import Settings
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.iam.dingtalk import DingTalkClient
from semantica_agent.modules.iam.models import AuthSession, DingTalkOAuthState, IamRole, IamUser
from semantica_agent.modules.iam.security import issue_session_jwt
from semantica_agent.modules.iam.usecases import (
    SessionUser,
    _as_utc,
    _build_session_user,
    _format_utc,
    _record_audit,
    _utc_now,
    ensure_builtin_roles,
)

DINGTALK_BIND_COOKIE_NAME = "semantica_dt_state_bind"


def _sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _sanitize_return_to(raw: str | None) -> str | None:
    if not raw:
        return None
    cleaned = raw.strip()
    if not cleaned.startswith("/") or cleaned.startswith("//"):
        return None
    return cleaned[:512]


class DingTalkStartData(BaseModel):
    """Payload returned by GET /api/v1/auth/dingtalk/start."""

    authorize_url: str
    state: str
    redirect_uri: str
    expires_in: int
    expires_at_utc: str


class DingTalkCallbackInput(BaseModel):
    """Payload for POST /api/v1/auth/dingtalk/callback."""

    auth_code: str = Field(min_length=1, max_length=512)
    state: str = Field(min_length=1, max_length=512)

    @field_validator("auth_code", "state", mode="before")
    @classmethod
    def _strip_required(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip()
        return value


class DingTalkCallbackData(BaseModel):
    """Response payload returned by POST /api/v1/auth/dingtalk/callback."""

    status: Literal["active", "pending"]
    access_token: str | None = None
    token_type: str | None = None
    expires_in: int | None = None
    expires_at_utc: str | None = None
    session_id: str | None = None
    user: SessionUser
    pending_reason: str | None = None
    return_to: str | None = None


def start_dingtalk_login(
    engine: Engine,
    settings: Settings,
    *,
    redirect_uri: str | None = None,
    return_to: str | None = None,
    request_id: str,
    now: datetime | None = None,
) -> tuple[DingTalkStartData, str]:
    """Generate browser-bound single-use state and build DingTalk OAuth authorize URL."""
    if not settings.dingtalk_enabled or not settings.dingtalk_client_id:
        raise AppError(
            status_code=503,
            code="AUTH_DINGTALK_NOT_CONFIGURED",
            message="DingTalk OAuth is not configured for this environment",
        )

    allowed_redirects = settings.parsed_dingtalk_allowed_redirect_uris
    if redirect_uri is not None and redirect_uri.strip():
        resolved_redirect = redirect_uri.strip()
        if resolved_redirect not in allowed_redirects:
            raise AppError(
                status_code=422,
                code="AUTH_DINGTALK_REDIRECT_URI_INVALID",
                message="Requested DingTalk callback redirect_uri is not registered",
            )
    else:
        resolved_redirect = settings.dingtalk_redirect_uri or ""

    ts = _utc_now(now)
    expires_at = ts + timedelta(seconds=settings.dingtalk_state_ttl_seconds)
    raw_state = secrets.token_urlsafe(32)
    bind_nonce = secrets.token_urlsafe(32)
    safe_return_to = _sanitize_return_to(return_to)

    session_factory = create_session_factory(engine)
    try:
        with session_factory() as session:
            session.add(
                DingTalkOAuthState(
                    state_hash=_sha256_hex(raw_state),
                    browser_bind_hash=_sha256_hex(bind_nonce),
                    redirect_uri=resolved_redirect,
                    return_to=safe_return_to,
                    created_at=ts,
                    expires_at=expires_at,
                    consumed_at=None,
                )
            )
            _record_audit(
                session,
                action="dingtalk_oauth_started",
                outcome="success",
                request_id=request_id,
                now=ts,
                reason_code="started",
            )
            session.commit()
    except SQLAlchemyError as exc:
        raise AppError(
            status_code=503,
            code="SERVICE_NOT_READY",
            message="Database dependency unavailable while starting DingTalk login",
        ) from exc

    query = urlencode(
        [
            ("redirect_uri", resolved_redirect),
            ("response_type", "code"),
            ("client_id", settings.dingtalk_client_id),
            ("scope", "openid corpid"),
            ("prompt", "consent"),
            ("state", raw_state),
        ]
    )
    authorize_url = f"{settings.dingtalk_oauth_authorize_url}?{query}"
    return (
        DingTalkStartData(
            authorize_url=authorize_url,
            state=raw_state,
            redirect_uri=resolved_redirect,
            expires_in=settings.dingtalk_state_ttl_seconds,
            expires_at_utc=_format_utc(expires_at),
        ),
        bind_nonce,
    )


def _audit_failure(engine: Engine, *, request_id: str, now: datetime, reason_code: str) -> None:
    session_factory = create_session_factory(engine)
    with session_factory() as session:
        _record_audit(
            session,
            action="dingtalk_login_failed",
            outcome="denied",
            request_id=request_id,
            now=now,
            reason_code=reason_code,
        )
        session.commit()


def complete_dingtalk_callback(
    engine: Engine,
    settings: Settings,
    dingtalk_client: DingTalkClient,
    payload: DingTalkCallbackInput,
    *,
    bind_nonce: str | None,
    request_id: str,
    now: datetime | None = None,
) -> DingTalkCallbackData:
    """Verify state, enforce corp allowlist, and log in or register pending DingTalk identity."""
    if not settings.dingtalk_enabled:
        raise AppError(
            status_code=503,
            code="AUTH_DINGTALK_NOT_CONFIGURED",
            message="DingTalk OAuth is not configured for this environment",
        )

    ts = _utc_now(now)
    state_hash = _sha256_hex(payload.state)
    session_factory = create_session_factory(engine)

    try:
        with session_factory() as session:
            state_row = session.get(DingTalkOAuthState, state_hash)
            if state_row is None:
                _record_audit(
                    session,
                    action="dingtalk_login_failed",
                    outcome="denied",
                    request_id=request_id,
                    now=ts,
                    reason_code="AUTH_DINGTALK_STATE_INVALID",
                )
                session.commit()
                raise AppError(
                    status_code=400,
                    code="AUTH_DINGTALK_STATE_INVALID",
                    message="DingTalk OAuth state is missing or unrecognized",
                )

            if state_row.consumed_at is not None:
                _record_audit(
                    session,
                    action="dingtalk_login_failed",
                    outcome="denied",
                    request_id=request_id,
                    now=ts,
                    reason_code="AUTH_DINGTALK_STATE_REPLAYED",
                )
                session.commit()
                raise AppError(
                    status_code=400,
                    code="AUTH_DINGTALK_STATE_REPLAYED",
                    message="DingTalk OAuth state has already been used",
                )

            if _as_utc(state_row.expires_at) <= ts:
                _record_audit(
                    session,
                    action="dingtalk_login_failed",
                    outcome="denied",
                    request_id=request_id,
                    now=ts,
                    reason_code="AUTH_DINGTALK_STATE_EXPIRED",
                )
                session.commit()
                raise AppError(
                    status_code=400,
                    code="AUTH_DINGTALK_STATE_EXPIRED",
                    message="DingTalk OAuth state has expired; please sign in again",
                )

            if not bind_nonce or not hmac.compare_digest(
                _sha256_hex(bind_nonce),
                state_row.browser_bind_hash,
            ):
                _record_audit(
                    session,
                    action="dingtalk_login_failed",
                    outcome="denied",
                    request_id=request_id,
                    now=ts,
                    reason_code="AUTH_DINGTALK_STATE_MISMATCH",
                )
                session.commit()
                raise AppError(
                    status_code=403,
                    code="AUTH_DINGTALK_STATE_MISMATCH",
                    message="DingTalk OAuth state does not match the initiating browser session",
                )

            update_res = session.execute(
                update(DingTalkOAuthState)
                .where(
                    DingTalkOAuthState.state_hash == state_hash,
                    DingTalkOAuthState.consumed_at.is_(None),
                )
                .values(consumed_at=ts)
            )
            if int(update_res.rowcount or 0) != 1:
                session.rollback()
                raise AppError(
                    status_code=400,
                    code="AUTH_DINGTALK_STATE_REPLAYED",
                    message="DingTalk OAuth state has already been used",
                )
            resolved_redirect = state_row.redirect_uri
            return_to = state_row.return_to
            session.commit()
    except SQLAlchemyError as exc:
        raise AppError(
            status_code=503,
            code="SERVICE_NOT_READY",
            message="Database dependency unavailable during DingTalk state verification",
        ) from exc

    try:
        profile = dingtalk_client.exchange_code_for_profile(
            auth_code=payload.auth_code,
            redirect_uri=resolved_redirect,
        )
    except AppError as exc:
        _audit_failure(engine, request_id=request_id, now=ts, reason_code=exc.code)
        raise

    allowed_corps = settings.parsed_dingtalk_allowed_corp_ids
    if allowed_corps and (not profile.corp_id or profile.corp_id not in allowed_corps):
        _audit_failure(
            engine,
            request_id=request_id,
            now=ts,
            reason_code="AUTH_DINGTALK_CORP_FORBIDDEN",
        )
        raise AppError(
            status_code=403,
            code="AUTH_DINGTALK_CORP_FORBIDDEN",
            message="Your enterprise corpId is not authorized to access this workspace",
        )

    ensure_builtin_roles(engine, now=ts)

    try:
        with session_factory() as session:
            user = session.scalar(
                select(IamUser).where(IamUser.dingtalk_union_id == profile.union_id)
            )
            if user is None:
                user_id = f"usr_{uuid4().hex[:12]}"
                username = f"dt_{_sha256_hex(profile.union_id)[:10]}"
                user = IamUser(
                    user_id=user_id,
                    username=username,
                    display_name=profile.display_name,
                    auth_method="dingtalk",
                    status="pending",
                    role_id="user",
                    password_hash=None,
                    external_subject=f"dingtalk:{profile.union_id}",
                    dingtalk_union_id=profile.union_id,
                    dingtalk_open_id=profile.open_id,
                    dingtalk_corp_id=profile.corp_id,
                    created_at=ts,
                    updated_at=ts,
                )
                session.add(user)
                _record_audit(
                    session,
                    action="dingtalk_first_login_pending",
                    outcome="pending",
                    request_id=request_id,
                    now=ts,
                    actor_user_id=user.user_id,
                    actor_username=user.username,
                    reason_code="IAM_USER_PENDING_GRANT",
                )
                session.commit()
                return DingTalkCallbackData(
                    status="pending",
                    user=SessionUser(
                        user_id=user.user_id,
                        username=user.username,
                        display_name=user.display_name,
                        auth_method=user.auth_method,
                        status="pending",
                        role_id=user.role_id,
                        role_name="待准入成员",
                        permissions=[],
                    ),
                    pending_reason="账号已登记，等待平台管理员或项目负责人审批准入并分配项目。",
                    return_to=return_to,
                )

            user.display_name = profile.display_name
            user.dingtalk_open_id = profile.open_id or user.dingtalk_open_id
            user.dingtalk_corp_id = profile.corp_id or user.dingtalk_corp_id
            user.updated_at = ts

            if user.status == "pending":
                _record_audit(
                    session,
                    action="dingtalk_pending_revisit",
                    outcome="pending",
                    request_id=request_id,
                    now=ts,
                    actor_user_id=user.user_id,
                    actor_username=user.username,
                    reason_code="IAM_USER_PENDING_GRANT",
                )
                session.commit()
                return DingTalkCallbackData(
                    status="pending",
                    user=SessionUser(
                        user_id=user.user_id,
                        username=user.username,
                        display_name=user.display_name,
                        auth_method=user.auth_method,
                        status="pending",
                        role_id=user.role_id,
                        role_name="待准入成员",
                        permissions=[],
                    ),
                    pending_reason="您的钉钉身份尚在等待管理员审批准入与分配授权项目。",
                    return_to=return_to,
                )

            if user.status == "disabled":
                _record_audit(
                    session,
                    action="dingtalk_login_failed",
                    outcome="denied",
                    request_id=request_id,
                    now=ts,
                    actor_user_id=user.user_id,
                    actor_username=user.username,
                    reason_code="AUTH_USER_DISABLED",
                )
                session.commit()
                raise AppError(
                    status_code=403,
                    code="AUTH_USER_DISABLED",
                    message="User account has been disabled or revoked",
                )

            role = session.scalar(select(IamRole).where(IamRole.role_id == user.role_id))
            if role is None or not role.enabled:
                _record_audit(
                    session,
                    action="dingtalk_login_failed",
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

            session_id = f"sess_{uuid4().hex[:16]}"
            expires_at = ts + timedelta(seconds=settings.session_ttl_seconds)
            session.add(
                AuthSession(
                    session_id=session_id,
                    user_id=user.user_id,
                    auth_method="dingtalk",
                    issued_at=ts,
                    expires_at=expires_at,
                )
            )
            _record_audit(
                session,
                action="dingtalk_login",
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
            return DingTalkCallbackData(
                status="active",
                access_token=token,
                token_type="Bearer",
                expires_in=settings.session_ttl_seconds,
                expires_at_utc=_format_utc(expires_at),
                session_id=session_id,
                user=_build_session_user(user, role),
                return_to=return_to,
            )
    except SQLAlchemyError as exc:
        raise AppError(
            status_code=503,
            code="SERVICE_NOT_READY",
            message="Database dependency unavailable during DingTalk login",
        ) from exc
