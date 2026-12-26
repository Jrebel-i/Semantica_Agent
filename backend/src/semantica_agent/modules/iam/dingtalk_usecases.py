"""DingTalk SSO OAuth start, browser-bound state verification, and admission use cases."""

import hashlib
import hmac
import secrets
from datetime import datetime, timedelta
from typing import Literal, Never
from urllib.parse import urlencode
from uuid import uuid4

from pydantic import BaseModel, Field, field_validator
from sqlalchemy import Engine, select, update
from sqlalchemy.orm import Session

from semantica_agent.config import Settings
from semantica_agent.core.envelope import project_row, strip_text
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import database_session, lock_write_scope
from semantica_agent.modules.iam.dingtalk import DingTalkClient
from semantica_agent.modules.iam.models import DingTalkOAuthState, IamRole, IamUser
from semantica_agent.modules.iam.usecases import (
    SessionUser,
    _as_utc,
    _format_utc,
    _record_audit,
    _utc_now,
    ensure_builtin_roles,
    finish_login,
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

    _strip_required = field_validator("auth_code", "state", mode="before")(strip_text)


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
        raise AppError.unavailable(
            "AUTH_DINGTALK_NOT_CONFIGURED", "DingTalk OAuth is not configured for this environment"
        )

    allowed_redirects = settings.parsed_dingtalk_allowed_redirect_uris
    if redirect_uri is not None and redirect_uri.strip():
        resolved_redirect = redirect_uri.strip()
        if resolved_redirect not in allowed_redirects:
            raise AppError.invalid(
                "AUTH_DINGTALK_REDIRECT_URI_INVALID",
                "Requested DingTalk callback redirect_uri is not registered",
            )
    else:
        resolved_redirect = settings.dingtalk_redirect_uri or ""

    ts = _utc_now(now)
    expires_at = ts + timedelta(seconds=settings.dingtalk_state_ttl_seconds)
    raw_state = secrets.token_urlsafe(32)
    bind_nonce = secrets.token_urlsafe(32)
    safe_return_to = _sanitize_return_to(return_to)

    with database_session(
        engine, "Database dependency unavailable while starting DingTalk login"
    ) as session:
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


def _audit_failure(
    session: Session, request_id: str, now: datetime, reason_code: str, user: IamUser | None = None
) -> None:
    _record_audit(
        session,
        action="dingtalk_login_failed",
        outcome="denied",
        request_id=request_id,
        now=now,
        reason_code=reason_code,
        actor_user_id=user.user_id if user else None,
        actor_username=user.username if user else None,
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
        raise AppError.unavailable(
            "AUTH_DINGTALK_NOT_CONFIGURED", "DingTalk OAuth is not configured for this environment"
        )

    ts = _utc_now(now)
    state_hash = _sha256_hex(payload.state)

    def deny(
        session: Session, status: int, code: str, message: str, user: IamUser | None = None
    ) -> Never:
        _audit_failure(session, request_id, ts, code, user)
        raise AppError(status_code=status, code=code, message=message)

    with database_session(
        engine, "Database dependency unavailable during DingTalk state verification"
    ) as session:
        state_row = session.get(DingTalkOAuthState, state_hash)
        if state_row is None:
            deny(
                session,
                400,
                "AUTH_DINGTALK_STATE_INVALID",
                "DingTalk OAuth state is missing or unrecognized",
            )
        if state_row.consumed_at is not None:
            deny(
                session,
                400,
                "AUTH_DINGTALK_STATE_REPLAYED",
                "DingTalk OAuth state has already been used",
            )
        if _as_utc(state_row.expires_at) <= ts:
            deny(
                session,
                400,
                "AUTH_DINGTALK_STATE_EXPIRED",
                "DingTalk OAuth state has expired; please sign in again",
            )
        if not bind_nonce or not hmac.compare_digest(
            _sha256_hex(bind_nonce), state_row.browser_bind_hash
        ):
            deny(
                session,
                403,
                "AUTH_DINGTALK_STATE_MISMATCH",
                "DingTalk OAuth state does not match the initiating browser session",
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

    try:
        profile = dingtalk_client.exchange_code_for_profile(
            auth_code=payload.auth_code,
            redirect_uri=resolved_redirect,
        )
    except AppError as exc:
        with database_session(engine) as session:
            _audit_failure(session, request_id, ts, exc.code)
        raise

    allowed_corps = settings.parsed_dingtalk_allowed_corp_ids
    if allowed_corps and (not profile.corp_id or profile.corp_id not in allowed_corps):
        with database_session(engine) as session:
            deny(
                session,
                403,
                "AUTH_DINGTALK_CORP_FORBIDDEN",
                "Your enterprise corpId is not authorized to access this workspace",
            )

    ensure_builtin_roles(engine, now=ts)

    with database_session(
        engine, "Database dependency unavailable during DingTalk login"
    ) as session:
        # Concurrent first registrations have no existing row to lock.
        lock_write_scope(session, "dingtalk", profile.union_id)
        user = session.scalar(
            select(IamUser).filter_by(dingtalk_union_id=profile.union_id).with_for_update()
        )
        first_visit = user is None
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
        else:
            user.display_name = profile.display_name
            user.dingtalk_open_id = profile.open_id or user.dingtalk_open_id
            user.dingtalk_corp_id = profile.corp_id or user.dingtalk_corp_id
            user.updated_at = ts

        if user.status == "pending":
            _record_audit(
                session,
                action="dingtalk_first_login_pending"
                if first_visit
                else "dingtalk_pending_revisit",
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
                user=project_row(SessionUser, user, role_name="待准入成员", permissions=[]),
                pending_reason="账号已登记，等待平台管理员或项目负责人审批准入并分配项目。"
                if first_visit
                else "您的钉钉身份尚在等待管理员审批准入与分配授权项目。",
                return_to=return_to,
            )
        if user.status == "disabled":
            deny(
                session,
                403,
                "AUTH_USER_DISABLED",
                "User account has been disabled or revoked",
                user,
            )
        role = session.get(IamRole, user.role_id)
        if role is None or not role.enabled:
            deny(
                session, 403, "IAM_PERMISSION_DENIED", "Assigned role is disabled or missing", user
            )
        login = finish_login(
            session, settings, user, role, method="dingtalk", request_id=request_id, ts=ts
        )
        return DingTalkCallbackData(status="active", return_to=return_to, **login.model_dump())
