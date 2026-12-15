"""Authenticated per-owner chat session controls."""

from math import ceil
from uuid import uuid4

from fastapi import APIRouter, Query, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from semantica_agent.core.envelope import ApiEnvelope, PaginatedData, make_envelope
from semantica_agent.core.errors import AppError
from semantica_agent.core.request_context import extract_bearer_token, get_request_id, get_trace_id
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.usecases import (
    SessionData,
    _record_audit,
    _utc_now,
    resolve_authenticated_session,
)
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.query.web import EditSQL, ValidationResult, revalidate
from semantica_agent.modules.workspace.model_pool import PersonalModelPool, personal_models

from .models import (
    ChatConfiguration,
    ChatSession,
    ChatSessionItem,
    CreateChatSession,
    Lifecycle,
    UpdateChatSession,
)

router = APIRouter(prefix="/api/v1/chat/sessions", tags=["chat"])


def _actor(request: Request):
    state = request.app.state
    return resolve_authenticated_session(
        state.engine, state.settings, extract_bearer_token(request)
    )


def _reply(request: Request, data):
    return make_envelope(
        code="OK",
        message="success",
        request_id=get_request_id(request),
        trace_id=get_trace_id(request),
        data=data,
    )


def _project(db: Session, actor: SessionData, pid: str, *, write=False):
    require_permission(actor, "ask:chat", project_id=pid)
    project = db.get(Project, pid, with_for_update=write)
    if project is None:
        raise AppError(status_code=404, code="PROJECT_NOT_FOUND", message="项目不存在")
    if project.status == "archived" and write:
        raise AppError(
            status_code=409, code="PROJECT_ARCHIVED", message="已归档项目仅可查看历史会话"
        )
    if project.status not in ("active", "archived"):
        raise AppError(status_code=409, code="PROJECT_NOT_READY", message="项目尚未就绪")
    return project


def _owned(db: Session, actor: SessionData, sid: str, pid: str | None, *, write=False):
    query = select(ChatSession).where(
        ChatSession.session_id == sid, ChatSession.owner_user_id == actor.user.user_id
    )
    row = db.scalar(query.with_for_update() if write else query)
    if row is None or (pid is not None and row.project_id != pid):
        raise AppError(status_code=404, code="CHAT_SESSION_NOT_FOUND", message="会话不存在")
    return row, _project(db, actor, row.project_id, write=write)


def _audit(db, actor, request, action, row):
    _record_audit(
        db,
        actor_user_id=actor.user.user_id,
        actor_username=actor.user.username,
        session_id=row.session_id,
        action=action,
        outcome="success",
        request_id=get_request_id(request),
        now=_utc_now(None),
    )


def _configuration(pool: PersonalModelPool, project: Project, config: ChatConfiguration):
    if project.project_type == "knowledge_only" and config.dialect is not None:
        raise AppError(
            status_code=422, code="CHAT_DIALECT_UNAVAILABLE", message="纯知识项目不支持方言"
        )
    if not pool.bound:
        raise AppError(
            status_code=412,
            code="CREDENTIAL_MISSING_USER_LITELLM_SK",
            message="请先在个人设置绑定个人模型密钥",
        )
    runner = next((r for r in pool.runners if r.agent_id == config.agent_runner), None)
    if runner is None or config.model_id not in runner.selected_model_ids:
        raise AppError(
            status_code=422,
            code="MODEL_NOT_AVAILABLE",
            message="模型不可用或运行器未就绪，请检查模型偏好",
        )
    model = next(m for m in runner.models if m.model_id == config.model_id)
    if config.thinking_level and config.thinking_level not in model.thinking_levels:
        raise AppError(
            status_code=422, code="CHAT_THINKING_UNAVAILABLE", message="当前模型不支持所选思考档位"
        )
    return dict(
        agent_runner=config.agent_runner,
        model_id=config.model_id,
        thinking_level=config.thinking_level,
        dialect=config.dialect or project.default_dialect,
    )


@router.post("", status_code=201)
def create_chat_session(
    request: Request, payload: CreateChatSession
) -> ApiEnvelope[ChatSessionItem]:
    actor = _actor(request)
    state = request.app.state
    require_permission(actor, "ask:chat", project_id=payload.project_id)
    pool = personal_models(state.engine, state.settings, actor=actor)
    with create_session_factory(state.engine).begin() as db:
        project = _project(db, actor, payload.project_id, write=True)
        row = ChatSession(
            session_id=uuid4().hex,
            owner_user_id=actor.user.user_id,
            lifecycle="active",
            updated_at=_utc_now(None),
            project_id=project.project_id,
            title=payload.title,
            **_configuration(pool, project, payload),
        )
        db.add(row)
        _audit(db, actor, request, "chat_created", row)
        return _reply(request, ChatSessionItem.model_validate(row))


@router.get("/{session_id}")
def get_chat_session(
    request: Request, session_id: str, project_id: str | None = None
) -> ApiEnvelope[ChatSessionItem]:
    with create_session_factory(request.app.state.engine)() as db:
        row, _ = _owned(db, _actor(request), session_id, project_id)
        return _reply(request, ChatSessionItem.model_validate(row))


@router.get("")
def list_chat_sessions(
    request: Request,
    project_id: str = Query(min_length=1, max_length=48),
    lifecycle: Lifecycle = "active",
    search: str = Query("", max_length=128),
    page: int = Query(1, ge=1, le=1000000),
    page_size: int = Query(20, ge=1, le=100),
) -> ApiEnvelope[PaginatedData[ChatSessionItem]]:
    actor = _actor(request)
    with create_session_factory(request.app.state.engine)() as db:
        _project(db, actor, project_id)
        query = select(ChatSession).where(
            ChatSession.owner_user_id == actor.user.user_id,
            ChatSession.project_id == project_id,
            ChatSession.lifecycle == lifecycle,
        )
        if term := search.strip():
            literal = term.replace("/", "//").replace("%", "/%").replace("_", "/_")
            query = query.where(ChatSession.title.ilike(f"%{literal}%", escape="/"))
        total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
        rows = db.scalars(
            query.order_by(ChatSession.updated_at.desc(), ChatSession.session_id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        return _reply(
            request,
            PaginatedData[ChatSessionItem](
                items=[ChatSessionItem.model_validate(row) for row in rows],
                page=page,
                page_size=page_size,
                total=total,
                total_pages=ceil(total / page_size),
            ),
        )


@router.patch("/{session_id}")
def update_chat_session(
    request: Request, session_id: str, payload: UpdateChatSession, project_id: str | None = None
) -> ApiEnvelope[ChatSessionItem]:
    actor = _actor(request)
    state = request.app.state
    factory = create_session_factory(state.engine)
    pool = None
    if payload.configuration is not None:
        # Release the preflight read before S03 opens its own connection. Recheck
        # session ownership and project access under the write locks below.
        with factory() as db:
            _owned(db, actor, session_id, project_id)
        pool = personal_models(state.engine, state.settings, actor=actor)
    with factory.begin() as db:
        row, project = _owned(db, actor, session_id, project_id, write=True)
        if len(payload.model_fields_set) != 1:
            raise AppError(status_code=422, code="VALIDATION_ERROR", message="请指定一项会话变更")
        if payload.lifecycle:
            row.lifecycle = payload.lifecycle
            action = "chat_archived" if row.lifecycle == "archived" else "chat_restored"
        elif payload.title:
            row.title = payload.title
            action = "chat_renamed"
        elif payload.configuration is not None and pool is not None:
            if row.lifecycle == "archived":
                raise AppError(status_code=409, code="CHAT_ARCHIVED", message="请先恢复会话")
            changes = _configuration(pool, project, payload.configuration)
            for field, value in changes.items():
                setattr(row, field, value)
            action = "chat_configured"
        else:
            raise AppError(status_code=422, code="VALIDATION_ERROR", message="会话变更不能为空")
        row.updated_at = _utc_now(None)
        _audit(db, actor, request, action, row)
        return _reply(request, ChatSessionItem.model_validate(row))


@router.delete("/{session_id}")
def delete_chat_session(
    request: Request, session_id: str, project_id: str | None = None
) -> ApiEnvelope[ChatSessionItem]:
    actor = _actor(request)
    with create_session_factory(request.app.state.engine).begin() as db:
        row, _ = _owned(db, actor, session_id, project_id, write=True)
        db.delete(row)
        _audit(db, actor, request, "chat_deleted", row)
        return _reply(request, ChatSessionItem.model_validate(row))


@router.post(
    "/{session_id}/messages/{message_id}/revalidate-sql",
    response_model=ApiEnvelope[ValidationResult],
)
def revalidate_sql(request: Request, session_id: str, message_id: str, payload: EditSQL):
    result = revalidate(request.app.state, _actor(request), session_id, message_id, payload)
    return _reply(request, result)
