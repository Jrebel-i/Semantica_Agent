"""Short-lived, audience-separated sandbox grants and the pi model gateway."""

import base64
import hashlib
import json
import secrets
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from typing import Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import and_, bindparam, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, load_only

from semantica_agent.core.errors import AppError
from semantica_agent.core.request_context import extract_bearer_token
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.credentials.models import Credential
from semantica_agent.modules.credentials.usecases import (
    PURPOSE_USER_LITELLM_SK,
    ResolvedCredential,
    _validate_approved_gateway,
    resolve_credential_secret,
)
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.models import AuthSession
from semantica_agent.modules.iam.usecases import (
    _SCOPED_JOB,
    SessionData,
    _as_utc,
    _authorized_projects,
    _current_user,
    _utc_now,
    resolve_job_actor,
)
from semantica_agent.modules.operations.probing import THINKING_LEVELS
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.workspace.model_pool import (
    PersonalModelPool,
    _binding_ref,
    _credential,
    personal_models,
)

from .attachments import invalid, require_vision
from .models import ChatRun, ChatSession
from .sandbox import SandboxRequest

router = APIRouter(
    prefix="/internal/chat/projects/{project_id}/runs/{run_id}/model/v1", include_in_schema=False
)


def _denied():
    return AppError.unauthorized("CHAT_GRANT_INVALID", "轮次授权无效或已过期")


def _digest(run: ChatRun, token: str, audience: str) -> str:
    # Cover the immutable scope so copying a digest cannot transfer authority.
    scope = (
        audience,
        run.run_id,
        run.session_id,
        run.login_session_id,
        run.user_id,
        run.project_id,
        run.release_id,
        run.backend,
        run.agent_runner,
        run.model_id,
        run.thinking_level,
        _as_utc(run.expires_at).isoformat(),
    )
    # Preserve outstanding pre-attachment grants, but freeze any supplied manifest.
    if run.clarification:
        scope += (run.clarification,)
    if run.runner_build:
        scope += (run.runner_build,)
    if run.context_manifest:
        scope += (run.context_manifest,)
    return hashlib.sha256(json.dumps([scope, token], sort_keys=True).encode()).hexdigest()


def issue(run: ChatRun, audience: str) -> str:
    token = secrets.token_urlsafe(32)
    digest = _digest(run, token, audience)
    if audience == "mcp":
        run.mcp_hash = digest
    elif audience == "model":
        run.model_hash = digest
    else:
        raise ValueError("unknown grant audience")
    return token


def sandbox_request(run: ChatRun, files=(), skills=()) -> SandboxRequest:
    """Bind both grants to the exact configuration persisted for this attempt."""
    return SandboxRequest(
        run.run_id,
        run.session_id,
        run.user_id,
        run.project_id,
        run.release_id,
        run.backend,
        run.model_id,
        run.thinking_level,
        run.content,
        issue(run, "mcp"),
        issue(run, "model"),
        attachments=files,
        skills=skills,
        agent_runner=run.agent_runner,
        runner_build=run.runner_build,
    )


def verify(db: Session, token: str, audience: str, project_id: str, run_id: str) -> ChatRun:
    run, _ = _authorize(db, token, audience, project_id, run_id)
    return run


_LIVE_RUN = (
    select(ChatRun, AuthSession.expires_at, ChatSession.lifecycle, ChatSession.thinking_level)
    .join(AuthSession, AuthSession.session_id == ChatRun.login_session_id)
    .join(ChatSession, ChatSession.session_id == ChatRun.session_id)
    .join(Project, Project.project_id == ChatRun.project_id)
    .where(
        ChatRun.run_id == bindparam("rid"),
        ChatRun.project_id == bindparam("pid"),
        ChatRun.status == "running",
        ChatRun.active_slot == ChatRun.session_id,
        AuthSession.user_id == ChatRun.user_id,
        AuthSession.revoked_at.is_(None),
        ChatSession.owner_user_id == ChatRun.user_id,
        ChatSession.project_id == ChatRun.project_id,
        ChatSession.agent_runner == ChatRun.agent_runner,
        ChatSession.model_id == ChatRun.model_id,
        Project.status == "active",
    )
    .execution_options(populate_existing=True)
)


# Reuse IAM's scoped role and membership projection, pinned to the initial grant owner.
_ACTOR = _SCOPED_JOB.subquery()
_FRAME = (
    _LIVE_RUN.add_columns(_ACTOR, Credential)
    .join(_ACTOR, _ACTOR.c.user_id == ChatRun.user_id)
    .join(
        Credential,
        and_(
            Credential.owner_type == "user",
            Credential.owner_id == ChatRun.user_id,
            Credential.purpose == PURPOSE_USER_LITELLM_SK,
        ),
    )
    .options(load_only(Credential.metadata_json))
)


def _authorize(
    db: Session,
    token: str,
    audience: str,
    project_id: str,
    run_id: str,
    *,
    frame_auth: ResolvedCredential | None = None,
) -> tuple[ChatRun, SessionData]:
    if not token or audience not in ("model", "mcp"):
        raise _denied()
    # Producers take the run lock separately, before this fresh authorization snapshot.
    params = dict(rid=run_id, pid=project_id)
    query = _LIVE_RUN
    if frame_auth is not None:
        params["uid"] = frame_auth.owner_id
        query = _FRAME
    row = db.execute(query, params).one_or_none()
    if row is None:
        raise _denied()
    run, login_expires, lifecycle, thinking = row[:4]
    expected = run.model_hash if audience == "model" else run.mcp_hash
    if not secrets.compare_digest(expected, _digest(run, token, audience)):
        raise _denied()
    now = _utc_now()
    if (
        _as_utc(login_expires) <= now
        or _as_utc(run.expires_at) <= now
        or lifecycle != ("evaluation" if run.is_evaluation else "active")
        or thinking != run.thinking_level
        or (not run.runner_build and run.agent_runner != "pi")
        or (audience == "model" and not run.search_done)
    ):
        raise _denied()
    if frame_auth is None:
        actor = resolve_job_actor(db, user_id=run.user_id, job_id=run_id, project_id=project_id)
    else:
        user = _current_user(row)
        actor = SessionData(
            session_id=run_id,
            expires_at_utc="",
            user=user,
            authorized_projects=_authorized_projects(user, (row,)),
        )
    require_permission(actor, "ask:chat", project_id=project_id)
    if run.is_evaluation:
        require_permission(actor, "eval:manage", project_id=project_id)
        require_permission(actor, "personal:workspace")
        credential = row.Credential if frame_auth is not None else _credential(db, run.user_id)
        if not credential or _binding_ref(credential) != (run.context_manifest or {}).get(
            "binding"
        ):
            raise _denied()
    if (run.context_manifest or {}).get("skills"):
        require_permission(actor, "personal:workspace")
    if frame_auth is not None:
        require_permission(actor, "personal:workspace")
        if row.Credential.credential_id != frame_auth.credential_id or _binding_ref(
            row.Credential
        ) != frame_auth.metadata.get("binding_ref", frame_auth.credential_id):
            raise _denied()
    return run, actor


class TextBlock(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["text"]
    text: str


class ImageURL(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str = Field(pattern=r"^data:image/png;base64,")


class ImageBlock(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["image_url"]
    image_url: ImageURL


class Message(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Literal["system", "user", "assistant"]
    content: str | list[TextBlock | ImageBlock]


class Completion(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model: str
    stream: Literal[True]
    messages: list[Message] = Field(min_length=1)
    max_tokens: int | None = Field(default=None, gt=0)
    stream_options: dict | None = None

    @model_validator(mode="before")
    @classmethod
    def _pi_options(cls, value: object) -> object:
        """Normalize pi RPC defaults without permitting storage or tool definitions."""
        if not isinstance(value, dict):
            return value
        body = value.copy()
        if body.get("store") is False:
            del body["store"]
        if body.get("tools") == []:
            del body["tools"]
        if "max_completion_tokens" in body:
            limit = body.pop("max_completion_tokens")
            if "max_tokens" in body or type(limit) is not int:
                raise ValueError("Invalid completion token limit")
            body["max_tokens"] = limit
        return body


def _check_images(payload: Completion, run: ChatRun, pool: PersonalModelPool):
    attachments = (run.context_manifest or {}).get("attachments", [])
    remaining = [
        (a["size_bytes"], a["sha256"]) for a in attachments if a["media_type"] == "image/png"
    ]
    if remaining:
        require_vision(pool, run)
    for message in payload.messages:
        if isinstance(message.content, str):
            continue
        for block in message.content:
            if not isinstance(block, ImageBlock):
                continue
            encoded = block.image_url.url.split(",", 1)[1]
            if message.role != "user" or not any(
                len(encoded) == 4 * ((n + 2) // 3) for n, _ in remaining
            ):
                raise invalid()
            try:
                raw = base64.b64decode(encoded, validate=True)
                if base64.b64encode(raw).decode() != encoded:
                    raise invalid()
                remaining.remove((len(raw), hashlib.sha256(raw).hexdigest()))
            except ValueError:
                raise invalid() from None
    if remaining:
        raise invalid()


def _chunks(connection, response, key, expires_at, recheck):
    # Only expose pi's text stream and token counts. Gateway diagnostics can contain credentials.
    tail = ""
    escaped_key = json.dumps(key)[1:-1]
    try:
        with response:
            while _utc_now() < expires_at:
                line = response.readline(1024 * 1024)
                if not line or not line.endswith(b"\n"):
                    break
                if not line.startswith(b"data:"):
                    continue
                data = line[5:].strip()
                if data == b"[DONE]":
                    recheck()
                    yield "data: [DONE]\n\n"
                    return
                item = json.loads(data)
                if "error" in item:
                    break
                choices = []
                for choice in item["choices"]:
                    delta = choice["delta"]
                    clean = {k: delta[k] for k in ("role", "content") if k in delta}
                    content = clean.get("content") or ""
                    if not isinstance(content, str) or key in tail + content:
                        raise ValueError
                    tail = (tail + content)[-(len(key) - 1) :]
                    choices.append(
                        dict(
                            index=choice["index"],
                            delta=clean,
                            finish_reason=choice.get("finish_reason"),
                        )
                    )
                chunk = {"choices": choices}
                if usage := item.get("usage"):
                    chunk["usage"] = {
                        k: usage[k]
                        for k in ("prompt_tokens", "completion_tokens", "total_tokens")
                        if k in usage
                    }
                encoded = json.dumps(chunk, ensure_ascii=False)
                if escaped_key in encoded:
                    break
                recheck()
                yield f"data: {encoded}\n\n"
    except (
        AppError,
        SQLAlchemyError,
        OSError,
        HTTPException,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        RecursionError,
    ):
        pass
    finally:
        connection.close()
    yield 'data: {"error":{"message":"Model stream interrupted"}}\n\n'


def _stream(base_url, key, body, expires_at, recheck, *, timeout):
    url = urlsplit(base_url)
    if (
        url.scheme not in ("http", "https")
        or not url.hostname
        or url.username is not None
        or url.query
        or url.fragment
    ):
        raise _denied()
    transport = HTTPSConnection if url.scheme == "https" else HTTPConnection
    connection = transport(url.hostname, url.port, timeout=timeout)
    encoded = json.dumps(body).encode()
    recheck()
    try:
        connection.request(
            "POST",
            url.path.rstrip("/") + "/chat/completions",
            encoded,
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer " + key,
                "Accept": "text/event-stream",
            },
        )
        response = connection.getresponse()
        if response.status != 200 or response.headers.get_content_type() != "text/event-stream":
            response.close()
            raise ValueError()
    except (OSError, HTTPException, ValueError):
        connection.close()
        raise AppError(
            status_code=502, code="CHAT_MODEL_UNAVAILABLE", message="模型网关不可用"
        ) from None
    return StreamingResponse(
        _chunks(connection, response, key, expires_at, recheck), media_type="text/event-stream"
    )


@router.post("/chat/completions")
def completions(request: Request, project_id: str, run_id: str, payload: Completion):
    from .router import _configuration

    if len(request.headers.getlist("authorization")) != 1:
        raise _denied()
    state = request.app.state
    factory = create_session_factory(state.engine)
    token = extract_bearer_token(request)
    with factory() as db:
        run, actor = _authorize(db, token, "model", project_id, run_id)
        if payload.model != run.model_id:
            raise AppError.forbidden("CHAT_MODEL_FORBIDDEN", "模型与轮次不匹配")
        project = db.get(Project, project_id)
    auth = resolve_credential_secret(
        state.engine,
        state.settings,
        owner_type="user",
        owner_id=run.user_id,
        purpose=PURPOSE_USER_LITELLM_SK,
    )
    url = _validate_approved_gateway(auth.metadata.get("base_url"), state.settings)
    pool = personal_models(state.engine, state.settings, actor=actor, selection=run)
    _configuration(pool, project, run)
    _check_images(payload, run, pool)

    def recheck():
        with factory() as db:
            _authorize(db, token, "model", project_id, run_id, frame_auth=auth)

    body = payload.model_dump(exclude_none=True)
    body["stream_options"] = {"include_usage": True}
    if run.thinking_level in THINKING_LEVELS and run.thinking_level != "off":
        body["reasoning_effort"] = run.thinking_level
    return _stream(
        url,
        auth.secret,
        body,
        _as_utc(run.expires_at),
        recheck,
        timeout=state.settings.chat_model_timeout_seconds,
    )
