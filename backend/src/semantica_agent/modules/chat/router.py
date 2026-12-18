"""Authenticated per-owner chat session controls."""

from datetime import timedelta
from hashlib import sha256
from math import ceil
from threading import Thread
from uuid import uuid4

from fastapi import APIRouter, Query, Request, UploadFile
from fastapi.responses import StreamingResponse
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from semantica_agent.core.envelope import ApiEnvelope, PaginatedData, make_envelope
from semantica_agent.core.errors import AppError
from semantica_agent.core.request_context import (
    extract_bearer_token,
    get_request_id,
    get_trace_id,
    resolve_project_scope,
)
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.builds.pg_retention import pin_release
from semantica_agent.modules.builds.views import read_release
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.usecases import (
    SessionData,
    _record_audit,
    _utc_now,
    resolve_authenticated_session,
)
from semantica_agent.modules.operations.models import AgentRunner
from semantica_agent.modules.operations.runners import _is_runner_selectable, active_build, allowed
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.query import execution
from semantica_agent.modules.query.web import EditSQL, ValidationResult, revalidate
from semantica_agent.modules.workspace.model_pool import PersonalModelPool, personal_models

from . import attachments, clarifications, grants, journal, shares
from .attachments import AttachmentItem, Draft, Drafts
from .models import (
    ChatConfiguration,
    ChatRun,
    ChatSession,
    ChatSessionItem,
    CreateChatSession,
    Lifecycle,
    RunItem,
    SendMessage,
    ShareItem,
    SharePreview,
    SharePreviewInput,
    StopMessage,
    UpdateChatSession,
)
from .producer import cancel_runtime, produce
from .sandbox import SandboxRequest


def _build(db, settings, agent_id):
    runner = db.get(AgentRunner, agent_id, with_for_update=True)
    if (
        not runner
        or not _is_runner_selectable(runner)
        or not allowed(settings, agent_id, active_build(runner))
    ):
        raise AppError(status_code=422, code="CHAT_RUNNER_UNAVAILABLE", message="运行器未就绪")
    return active_build(runner)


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


def _require_active_project(project: Project):
    if project.status == "archived":
        raise AppError(
            status_code=409, code="PROJECT_ARCHIVED", message="已归档项目仅可查看历史会话"
        )
    if project.status != "active":
        raise AppError(status_code=409, code="PROJECT_NOT_READY", message="项目尚未就绪")


def _project(db: Session, actor: SessionData, pid: str, *, write=False):
    require_permission(actor, "ask:chat", project_id=pid)
    project = db.get(Project, pid, with_for_update=write)
    if project is None:
        raise AppError(status_code=404, code="PROJECT_NOT_FOUND", message="项目不存在")
    if write or project.status != "archived":
        _require_active_project(project)
    return project


def _owned(db: Session, actor: SessionData, sid: str, pid: str | None, *, write=False):
    query = select(ChatSession).where(
        ChatSession.session_id == sid,
        ChatSession.owner_user_id == actor.user.user_id,
        ChatSession.lifecycle != "evaluation",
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
        _build(db, state.settings, payload.agent_runner)
        db.add(row)
        db.flush()
        _audit(db, actor, request, "chat_created", row)
        return _reply(request, ChatSessionItem.model_validate(row))


@router.get("/{session_id}")
def get_chat_session(
    request: Request, session_id: str, project_id: str | None = None
) -> ApiEnvelope[ChatSessionItem]:
    with create_session_factory(request.app.state.engine).begin() as db:
        row, _ = _owned(db, _actor(request), session_id, project_id)
        result = ChatSessionItem.model_validate(row)
        result.runs = journal.history(db, session_id, settings=request.app.state.settings)
        result.shares = shares.owned(db, row)
        return _reply(request, result)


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
            query.order_by(
                ChatSession.pinned.desc(),
                ChatSession.updated_at.desc(),
                ChatSession.session_id.desc(),
            )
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


@router.post("/{session_id}/share-preview")
def preview_chat_share(
    request: Request, session_id: str, payload: SharePreviewInput, project_id: str | None = None
) -> ApiEnvelope[SharePreview]:
    state = request.app.state
    actor = _actor(request)
    pid = resolve_project_scope(request, project_id)
    with create_session_factory(state.engine)() as db:
        row, project = _owned(db, actor, session_id, pid, write=False)
        _require_active_project(project)
        return _reply(request, shares.preview(db, row, payload.message_id, state.settings))


@router.patch("/{session_id}")
def update_chat_session(
    request: Request, session_id: str, payload: UpdateChatSession, project_id: str | None = None
) -> ApiEnvelope[ChatSessionItem]:
    project_id = resolve_project_scope(request, project_id)
    actor = _actor(request)
    state = request.app.state
    factory = create_session_factory(state.engine)
    stopped = None
    analyses = []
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
        if payload.pinned is not None:
            if row.lifecycle != "active":
                raise AppError(status_code=409, code="CHAT_ARCHIVED", message="请先恢复会话")
            row.pinned = payload.pinned
            action = "chat_pinned" if row.pinned else "chat_unpinned"
        elif payload.share:
            shares.create(db, row, payload.share, state.settings)
            action = "chat_shared"
        elif payload.lifecycle:
            if payload.lifecycle == "archived":
                from .analysis import interrupt

                analyses = interrupt(db, session_id)
                stopped = journal.cancel(db, session_id)
            row.lifecycle = payload.lifecycle
            action = "chat_archived" if row.lifecycle == "archived" else "chat_restored"
        elif payload.title:
            row.title = payload.title
            action = "chat_renamed"
        elif payload.configuration is not None and pool is not None:
            if row.lifecycle == "archived":
                raise AppError(status_code=409, code="CHAT_ARCHIVED", message="请先恢复会话")
            if db.scalar(select(ChatRun.run_id).where(ChatRun.active_slot == session_id)):
                raise _busy()
            changes = _configuration(pool, project, payload.configuration)
            for field, value in changes.items():
                setattr(row, field, value)
            action = "chat_configured"
        else:
            raise AppError(status_code=422, code="VALIDATION_ERROR", message="会话变更不能为空")
        if payload.pinned is None:
            row.updated_at = _utc_now(None)
        _audit(db, actor, request, action, row)
        result = ChatSessionItem.model_validate(row)
        result.shares = shares.owned(db, row)
    cancel_runtime(state, stopped)
    for attempt in analyses:
        cancel_runtime(state, attempt)
    return _reply(request, result)


@router.delete("/{session_id}")
def delete_chat_session(
    request: Request, session_id: str, project_id: str | None = None
) -> ApiEnvelope[ChatSessionItem]:
    actor = _actor(request)
    with create_session_factory(request.app.state.engine).begin() as db:
        row, _ = _owned(db, actor, session_id, project_id, write=True)
        stopped = journal.cancel(db, session_id)
        from .analysis import interrupt

        analyses = interrupt(db, session_id)
        files = execution.check_session_deletion(db, session_id)
        db.delete(row)
        _audit(db, actor, request, "chat_deleted", row)
    from semantica_agent.modules.query.result_export import cleanup

    for attempt in analyses:
        cancel_runtime(request.app.state, attempt)
    if files:
        cleanup(request.app.state.engine, request.app.state.settings, files)
    cancel_runtime(request.app.state, stopped)
    return _reply(request, ChatSessionItem.model_validate(row))


@router.post(
    "/{session_id}/messages/{message_id}/revalidate-sql",
    response_model=ApiEnvelope[ValidationResult],
)
def revalidate_sql(
    request: Request,
    session_id: str,
    message_id: str,
    payload: EditSQL,
    project_id: str | None = None,
):
    project_id = resolve_project_scope(request, project_id)
    result = revalidate(
        request.app.state, _actor(request), session_id, message_id, payload, project_id
    )
    return _reply(request, result)


def _reader(db, request, sid, pid):
    _owned(db, _actor(request), sid, pid)


def _prior(db, sid, payload, fingerprint):
    old = db.scalar(
        select(ChatRun).where(
            ChatRun.session_id == sid, ChatRun.client_request_id == payload.client_request_id
        )
    )
    if old and old.fingerprint != fingerprint:
        raise AppError(
            status_code=409, code="CHAT_IDEMPOTENCY_CONFLICT", message="请求编号已用于其他内容"
        )
    return old


def _busy():
    return AppError(status_code=409, code="CHAT_BUSY", message="会话已有进行中的轮次")


def _start(request, sid, pid, payload):
    state = request.app.state
    factory = create_session_factory(state.engine)
    actor = _actor(request)
    fingerprint = sha256(payload.model_dump_json().encode()).hexdigest()
    with factory() as db:
        chat, _ = _owned(db, actor, sid, pid)
        if old := _prior(db, sid, payload, fingerprint):
            return old.run_id
        pid = chat.project_id
    if not payload.content.strip():
        raise AppError(status_code=422, code="CHAT_EMPTY", message="请输入问题")
    pool = personal_models(state.engine, state.settings, actor=actor)
    with factory() as db:
        chat, project = _owned(db, actor, sid, pid)
        _configuration(pool, project, payload)
    if not getattr(state, "chat_sandbox", None):
        raise AppError(
            status_code=503, code="CHAT_SANDBOX_UNAVAILABLE", message="隔离运行环境未就绪"
        )
    uid = actor.user.user_id
    view = read_release(state.engine, state.settings, pid, user_id=uid)
    try:
        with factory.begin() as db:
            chat, project = _owned(db, actor, sid, pid, write=True)
            if chat.lifecycle != "active":
                raise AppError(status_code=409, code="CHAT_ARCHIVED", message="请先恢复会话")
            if old := _prior(db, sid, payload, fingerprint):
                return old.run_id
            active = db.scalar(select(ChatRun).where(ChatRun.active_slot == sid).with_for_update())
            if active:
                journal.expire(db, active)
                if active.active_slot:
                    raise _busy()
            pin_release(db, uid, pid, view.release_id, permission="ask:chat")
            config = _configuration(pool, project, payload)
            now = _utc_now()
            chat.updated_at = now
            for k, v in config.items():
                setattr(chat, k, v)
            files, skills, manifest = attachments.consume(db, chat, actor, pool, payload)
            run = ChatRun(
                runner_build=_build(db, state.settings, payload.agent_runner),
                context_manifest=manifest,
                run_id=uuid4().hex,
                session_id=sid,
                login_session_id=actor.session_id,
                user_id=uid,
                project_id=pid,
                message_id=uuid4().hex,
                client_request_id=payload.client_request_id,
                fingerprint=fingerprint,
                active_slot=sid,
                content=payload.content,
                status="running",
                release_id=view.release_id,
                backend=view.storage_backend,
                created_at=now,
                expires_at=now + timedelta(minutes=5),
                **config,
            )
            req = SandboxRequest(
                run.run_id,
                sid,
                uid,
                pid,
                run.release_id,
                run.backend,
                run.model_id,
                run.thinking_level,
                run.content,
                grants.issue(run, "mcp"),
                grants.issue(run, "model"),
                agent_runner=run.agent_runner,
                runner_build=run.runner_build,
                attachments=files,
                skills=skills,
            )
            db.add(run)
            _audit(db, actor, request, "chat_sent", chat)
    except IntegrityError:
        with factory() as db:
            if old := _prior(db, sid, payload, fingerprint):
                return old.run_id
        raise _busy() from None
    Thread(
        target=produce,
        args=(state, req, project.project_type, request.state.observation),
        daemon=True,
    ).start()
    return run.run_id


_SSE = {200: {"content": {"text/event-stream": {"schema": {"type": "string"}}}}}


@router.post("/{session_id}/messages", response_class=StreamingResponse, responses=_SSE)
def send(request: Request, session_id: str, payload: SendMessage, project_id: str | None = None):
    rid = _start(request, session_id, project_id, payload)
    return journal.subscribe(request, session_id, rid, project_id, 0, _reader)


@router.get("/{session_id}/runs/{run_id}/events", response_class=StreamingResponse, responses=_SSE)
def replay(
    request: Request,
    session_id: str,
    run_id: str,
    project_id: str | None = None,
    after: int = Query(0, ge=0),
):
    return journal.subscribe(request, session_id, run_id, project_id, after, _reader)


@router.post(
    "/{session_id}/clarifications/{clarification_id}/resolve",
    response_class=StreamingResponse,
    responses=_SSE,
)
def resolve_meaning(
    request: Request,
    session_id: str,
    clarification_id: str,
    payload: clarifications.SelectMeaning,
    project_id: str | None = None,
):
    return clarifications.handle(request, session_id, clarification_id, project_id, payload)


@router.post(
    "/{session_id}/clarifications/{clarification_id}/continue",
    response_class=StreamingResponse,
    responses=_SSE,
)
def continue_answer(
    request: Request,
    session_id: str,
    clarification_id: str,
    payload: clarifications.ContinueAnswer,
    project_id: str | None = None,
):
    return clarifications.handle(request, session_id, clarification_id, project_id, payload)


@router.post("/{session_id}/stop")
def stop(
    request: Request, session_id: str, payload: StopMessage, project_id: str | None = None
) -> ApiEnvelope[RunItem]:
    actor = _actor(request)
    with create_session_factory(request.app.state.engine).begin() as db:
        chat, _ = _owned(db, actor, session_id, project_id, write=True)
        stopped = journal.cancel(db, session_id, payload.run_id)
        if stopped:
            _audit(db, actor, request, "chat_stopped", chat)
        result = journal.item(
            db, journal.find(db, session_id, payload.run_id), settings=request.app.state.settings
        )
    cancel_runtime(request.app.state, stopped)
    return _reply(request, result)


upload_router = APIRouter(route_class=attachments.UploadRoute)


@upload_router.post("/{session_id}/attachments", status_code=201)
def upload_attachment(
    request: Request, session_id: str, file: UploadFile, project_id: str | None = None
) -> ApiEnvelope[AttachmentItem]:
    actor = _actor(request)
    content = file.file.read(attachments.MAX_FILE + 1)
    with create_session_factory(request.app.state.engine).begin() as db:
        chat, _ = _owned(db, actor, session_id, project_id, write=True)
        item = attachments.create(db, chat, file.filename, content)
        _audit(db, actor, request, "chat_attachment_added", chat)
    return _reply(request, item)


router.include_router(upload_router)


@router.get("/{session_id}/attachments")
def list_attachments(
    request: Request, session_id: str, project_id: str | None = None
) -> ApiEnvelope[Drafts]:
    with create_session_factory(request.app.state.engine)() as db:
        _reader(db, request, session_id, project_id)
        rows = db.scalars(
            select(Draft)
            .where(Draft.session_id == session_id)
            .order_by(Draft.created_at, Draft.attachment_id)
        )
        return _reply(request, Drafts(items=[AttachmentItem.model_validate(r) for r in rows]))


@router.delete("/{session_id}/attachments/{attachment_id}")
def delete_attachment(
    request: Request, session_id: str, attachment_id: str, project_id: str | None = None
) -> ApiEnvelope[AttachmentItem]:
    actor = _actor(request)
    with create_session_factory(request.app.state.engine).begin() as db:
        chat, _ = _owned(db, actor, session_id, project_id, write=True)
        row = db.scalar(
            select(Draft)
            .where(Draft.session_id == session_id, Draft.attachment_id == attachment_id)
            .with_for_update()
        )
        if not row:
            raise attachments.missing()
        db.delete(row)
        _audit(db, actor, request, "chat_attachment_removed", chat)
        return _reply(request, AttachmentItem.model_validate(row))


share_router = APIRouter(prefix="/api/v1/chat/shares", tags=["chat"])


@share_router.get("/{share_id}")
def read_share(
    request: Request, share_id: str, project_id: str | None = None
) -> ApiEnvelope[ShareItem]:
    actor = _actor(request)
    with create_session_factory(request.app.state.engine)() as db:
        item, _ = shares.access(db, actor, share_id, resolve_project_scope(request, project_id))
        return _reply(request, item)


@share_router.delete("/{share_id}")
def revoke_share(
    request: Request, share_id: str, project_id: str | None = None
) -> ApiEnvelope[ShareItem]:
    actor = _actor(request)
    with create_session_factory(request.app.state.engine).begin() as db:
        item, source = shares.access(
            db, actor, share_id, resolve_project_scope(request, project_id), operation="revoke"
        )
        _audit(db, actor, request, "chat_share_revoked", source)
        return _reply(request, item)


@share_router.post("/{share_id}/clone", status_code=201)
def clone_share(
    request: Request, share_id: str, payload: ChatConfiguration, project_id: str | None = None
) -> ApiEnvelope[ChatSessionItem]:
    actor = _actor(request)
    state = request.app.state
    factory = create_session_factory(state.engine)
    scope = resolve_project_scope(request, project_id)
    with factory() as db:
        snapshot, _ = shares.access(db, actor, share_id, scope)
    pool = personal_models(state.engine, state.settings, actor=actor)
    with factory.begin() as db:
        project = _project(db, actor, snapshot.project_id, write=True)
        item, _ = shares.access(db, actor, share_id, project.project_id, operation="clone")
        config = _configuration(pool, project, payload)
        _build(db, state.settings, payload.agent_runner)
        row = ChatSession(
            session_id=uuid4().hex,
            owner_user_id=actor.user.user_id,
            lifecycle="active",
            updated_at=_utc_now(),
            project_id=project.project_id,
            title="分享问答",
            shared_summary=shares.copy_summary(item),
            **config,
        )
        db.add(row)
        db.flush()
        _audit(db, actor, request, "chat_cloned", row)
        return _reply(request, ChatSessionItem.model_validate(row))


@router.get("/{session_id}/messages/{message_id}/queries")
def message_queries(
    request: Request, session_id: str, message_id: str, project_id: str | None = None
) -> ApiEnvelope[execution.Queries]:
    project_id = resolve_project_scope(request, project_id)
    return _reply(
        request,
        execution.history(request.app.state, _actor(request), session_id, message_id, project_id),
    )


@router.post("/{session_id}/messages/{message_id}/execute-query")
def execute_query(
    request: Request,
    session_id: str,
    message_id: str,
    payload: execution.Confirmation,
    project_id: str | None = None,
) -> ApiEnvelope[execution.QueryExecution]:
    project_id = resolve_project_scope(request, project_id)
    return _reply(
        request,
        execution.confirm(
            request.app.state, _actor(request), session_id, message_id, project_id, payload
        ),
    )
