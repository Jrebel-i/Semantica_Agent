"""Authenticated per-owner chat session controls."""

from collections import defaultdict
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from itertools import permutations
from uuid import uuid4

from fastapi import APIRouter, Query, Request, Response, UploadFile
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from semantica_agent.core.envelope import ApiEnvelope, PaginatedData
from semantica_agent.core.errors import AppError
from semantica_agent.core.request_context import (
    get_request_id,
    reply,
    resolve_project_scope,
)
from semantica_agent.db.engine import (
    create_session_factory,
    database_session,
    read_snapshot,
    scalar_page,
)
from semantica_agent.modules.builds.pg_retention import pin_release
from semantica_agent.modules.builds.views import read_release
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.dependencies import require_actor
from semantica_agent.modules.iam.usecases import (
    SessionData,
    _as_utc,
    _record_audit,
    _utc_now,
)
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.query import cli_business, cli_physical, cli_plans, execution, plans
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
from .producer import cancel_runtime, launch
from .sandbox import current_build


@contextmanager
def _source_snapshot(engine):
    with read_snapshot(engine) as db:
        db.info["source_snapshot"] = {}
        try:
            yield db
        finally:
            db.info.pop("source_snapshot", None)


def _build(db, settings, agent_id):
    build, _ = current_build(db, settings.chat_sandbox, agent_id, lock=True)
    if not build:
        raise AppError.invalid("CHAT_RUNNER_UNAVAILABLE", "运行器未就绪")
    return build


router = APIRouter(prefix="/api/v1/chat/sessions", tags=["chat"])


def _actor_scope(request, project_id):
    # Keep authentication first on these routes. Scope validation strips the query
    # and checks it against the optional header before any project access.
    actor = require_actor(request, project_id=(project_id or "").strip() or None)
    return actor, resolve_project_scope(request, project_id)


def _require_active_project(project: Project):
    if project.status == "archived":
        raise AppError.conflict("PROJECT_ARCHIVED", "已归档项目仅可查看历史会话")
    if project.status != "active":
        raise AppError.conflict("PROJECT_NOT_READY", "项目尚未就绪")


def _project(db: Session, actor: SessionData, pid: str, *, write=False):
    require_permission(actor, "ask:chat", project_id=pid)
    project = db.get(Project, pid, with_for_update=write)
    if project is None:
        raise AppError.not_found("PROJECT_NOT_FOUND", "项目不存在")
    if write or project.status != "archived":
        _require_active_project(project)
    return project


@cli_plans.router.get("/business-requests")
def business_requests(
    request: Request, project_id: str
) -> ApiEnvelope[cli_business.BusinessRequests]:
    actor = cli_plans._owner(request, project_id)
    state = request.app.state
    with _source_snapshot(state.engine) as db:
        project = _project(db, actor, project_id)
        _require_active_project(project)
        if project.project_type != "warehouse":
            raise plans.stale()
        return reply(
            request, cli_business.listing(db, state.settings, actor.user.user_id, project_id)
        )


@cli_plans.router.post("/business-requests/{request_id}/confirm")
def confirm_business(
    request: Request, project_id: str, request_id: str, payload: cli_physical.PurposeDecision
) -> ApiEnvelope[cli_plans.CliPlan]:
    actor = cli_plans._owner(request, project_id)
    return reply(
        request, cli_business.resolve(request, actor, project_id, request_id, payload, confirm=True)
    )


@cli_plans.router.post("/business-requests/{request_id}/cancel")
def cancel_business(
    request: Request, project_id: str, request_id: str, payload: cli_physical.PurposeDecision
) -> ApiEnvelope[None]:
    actor = cli_plans._owner(request, project_id)
    return reply(
        request,
        cli_business.resolve(request, actor, project_id, request_id, payload, confirm=False),
    )


def _snapshot_view(db, settings, project, release_id, *, actor_user_id):
    """Apply the same source restrictions as read_release within the caller's snapshot."""
    from semantica_agent.modules.builds.models import Build
    from semantica_agent.modules.builds.policy import baseline, digest, published_row, restrict
    from semantica_agent.modules.builds.usecases import check_scope
    from semantica_agent.modules.builds.views import (
        ReleaseView,
        _exclude_withdrawn,
        hide_topics,
        live_source_restrictions,
        online_policy,
        project_release,
        require_native_release,
    )

    pid = project.project_id
    build = published_row(db, pid, release_id, Build.storage_backend)
    if not build or build.storage_backend != "postgresql":
        raise AppError.conflict("INVALID_CLARIFICATION", "发布已失效")
    if digest(build.manifest) != build.published_digest:
        raise AppError.unavailable("RELEASE_INVALID", "发布清单无法核验")
    inputs = project_release(baseline(db, pid, release_id))
    require_native_release(project, inputs)
    a_recall, a_frozen = online_policy(db, inputs, release_id)
    if inputs["b_version"]:
        check_scope(db, settings, pid, inputs)
    docs, blocked = live_source_restrictions(
        db,
        pid,
        inputs,
        online_recall=a_recall,
        actor_user_id=actor_user_id,
        permission="ask:chat",
    )
    withdrawn = _exclude_withdrawn(db, pid, inputs, blocked=docs)
    hidden = blocked.keys() & inputs.get("topics", {}).keys()
    restrict(inputs, {ref: reasons for ref, reasons in blocked.items() if ref not in hidden})
    hide_topics(inputs, hidden)
    withdrawn |= hidden
    return ReleaseView(
        pid,
        release_id,
        inputs,
        None,
        build.storage_backend,
        build.published_digest,
        len(inputs["chunks"]) + len(inputs["graph"]),
        a_recall,
        withdrawn,
        a_frozen=a_frozen,
    )


def _options_valid_in_view(ctx, release, options):
    from semantica_agent.modules.mcp import evidence

    evidence.bind(ctx, release)
    view = release.manifest
    refs = set()
    for item in options:
        ref = item["evidence_ref"]
        if ref.startswith(("concept:", "metric:", "segment:", "binding:")):
            refs.add(ref)
            continue
        path, sep, _ = ref.rpartition("#")
        if not sep or release.a_frozen or not release.a_recall_enabled:
            raise AppError.conflict("INVALID_CLARIFICATION", "出处已不可用")
        if not any(
            c["zone"] == "A"
            and c["id"] in ctx.evidence
            and ctx.evidence[c["id"]]["file_path"] == path
            and c["source"] == ctx.evidence[c["id"]]["anchor"]
            for c in view["chunks"]
        ):
            raise AppError.conflict("INVALID_CLARIFICATION", "出处已不可用")
    if not refs:
        return
    nodes = {node["id"]: node for node in view["graph"] if node["zone"] == "C"}
    if (
        not refs <= nodes.keys()
        or not refs <= ctx.evidence.keys()
        or refs.intersection(view["quarantine"])
    ):
        raise AppError.conflict("INVALID_CLARIFICATION", "候选实体已失效")
    for item in options:
        if item["can_generate_sql"] and (
            not item["selected_refs"]
            or any(
                ref not in nodes
                or ref in view["quarantine"]
                or nodes[ref]["kind"] not in {"metric", "segment", "binding"}
                or not view["evidence"].get(ref, {}).get("sql_eligible")
                for ref in item["selected_refs"]
            )
        ):
            raise AppError.conflict("INVALID_CLARIFICATION", "候选口径不可执行")


def _clarification_deadlines(db, settings, project, uid, now):
    from semantica_agent.modules.mcp import clarifications as cli_cards
    from semantica_agent.modules.mcp.models import CliClarification, McpSession
    from semantica_agent.modules.workspace.models import McpServiceAccount as SA

    pid = project.project_id
    cards = (
        select(McpSession, CliClarification.options, SA.expires_at)
        .join(SA, SA.sa_id == McpSession.sa_id)
        .join(
            CliClarification, CliClarification.clarification_id == McpSession.active_clarification
        )
        .where(
            McpSession.user_id == uid,
            McpSession.project_id == pid,
            McpSession.initialized.is_(True),
            McpSession.searched_release == McpSession.release_id,
            SA.owner_user_id == uid,
            SA.project_id == pid,
            SA.revoked_at.is_(None),
            SA.expires_at > now,
            CliClarification.session_hash == McpSession.session_hash,
            CliClarification.selected_option_key.is_(None),
        )
    )
    by_release = defaultdict(list)
    for ctx, options, expiry in db.execute(cards):
        try:
            cli_cards._authorize(db, ctx)
        except AppError:
            continue
        by_release[ctx.release_id].append((ctx, options, _as_utc(expiry)))

    for release_id, rows in by_release.items():
        try:
            release = _snapshot_view(db, settings, project, release_id, actor_user_id=uid)
        except AppError as exc:
            if exc.code in {"INVALID_CLARIFICATION", "RELEASE_UNAVAILABLE"}:
                continue
            raise
        for ctx, options, expiry in rows:
            try:
                _options_valid_in_view(ctx, release, options)
            except AppError:
                continue
            yield expiry


@cli_plans.router.get("/cli-tasks/summary")
def cli_tasks_summary(request: Request, project_id: str) -> ApiEnvelope[dict]:
    actor = cli_plans._owner(request, project_id)
    uid = actor.user.user_id
    state = request.app.state
    counts = dict(clarification=0, metric_purpose=0, physical_request=0, query_plan=0)
    deadlines = []
    with _source_snapshot(state.engine) as db:
        now = _utc_now()
        project = _project(db, actor, project_id)
        _require_active_project(project)
        deadlines.extend(_clarification_deadlines(db, state.settings, project, uid, now))
        counts["clarification"] = len(deadlines)
        if project.project_type == "warehouse":
            for kind, end in cli_plans.task_deadlines(db, state.settings, actor, project_id, now):
                counts[kind] += 1
                deadlines.append(datetime.fromtimestamp(end, UTC))
    return reply(
        request,
        dict(
            project_id=project_id,
            as_of=now,
            counts=counts,
            total=sum(counts.values()),
            next_expiry_at=min(deadlines, default=None),
        ),
    )


def _owned(db: Session, actor: SessionData, sid: str, pid: str | None, *, write=False):
    query = select(ChatSession).where(
        ChatSession.session_id == sid,
        ChatSession.owner_user_id == actor.user.user_id,
        ChatSession.lifecycle != "evaluation",
    )
    row = db.scalar(query.with_for_update() if write else query)
    if row is None or (pid is not None and row.project_id != pid):
        raise AppError.not_found("CHAT_SESSION_NOT_FOUND", "会话不存在")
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
        raise AppError.invalid("CHAT_DIALECT_UNAVAILABLE", "纯知识项目不支持方言")
    if not pool.bound:
        raise AppError.precondition_failed(
            "CREDENTIAL_MISSING_USER_LITELLM_SK", "请先在个人设置绑定个人模型密钥"
        )
    runner = next((r for r in pool.runners if r.agent_id == config.agent_runner), None)
    if runner is None or config.model_id not in runner.selected_model_ids:
        raise AppError.invalid("MODEL_NOT_AVAILABLE", "模型不可用或运行器未就绪，请检查模型偏好")
    model = next(m for m in runner.models if m.model_id == config.model_id)
    if config.thinking_level and config.thinking_level not in model.thinking_levels:
        raise AppError.invalid("CHAT_THINKING_UNAVAILABLE", "当前模型不支持所选思考档位")
    return dict(
        agent_runner=config.agent_runner,
        model_id=config.model_id,
        thinking_level=config.thinking_level,
        dialect=config.dialect or project.default_dialect,
    )


def _session_item(db, row, cache=None):
    item = ChatSessionItem.model_validate(row)
    if item.shared_summary and not shares.visible_summary(
        db, row.project_id, row.shared_summary, cache
    ):
        item.shared_summary = None
    return item


def _insert_session(db, request, actor, project, pool, payload, share=None):
    config = _configuration(pool, project, payload)
    _build(db, request.app.state.settings, payload.agent_runner)
    row = ChatSession(
        session_id=uuid4().hex,
        owner_user_id=actor.user.user_id,
        lifecycle="active",
        updated_at=_utc_now(),
        project_id=project.project_id,
        title="分享问答" if share else payload.title,
        **config,
    )
    if share:
        row.shared_summary = share
    db.add(row)
    db.flush()
    _audit(db, actor, request, "chat_cloned" if share else "chat_created", row)
    return reply(request, _session_item(db, row))


@router.post("", status_code=201)
def create_chat_session(
    request: Request, payload: CreateChatSession
) -> ApiEnvelope[ChatSessionItem]:
    actor = require_actor(request, project_id=payload.project_id)
    state = request.app.state
    require_permission(actor, "ask:chat", project_id=payload.project_id)
    pool = personal_models(state.engine, state.settings, actor=actor, selection=payload)
    with create_session_factory(state.engine).begin() as db:
        project = _project(db, actor, payload.project_id, write=True)
        return _insert_session(db, request, actor, project, pool, payload)


@router.get("/{session_id}")
def get_chat_session(
    request: Request,
    response: Response,
    session_id: str,
    project_id: str | None = None,
    run_limit: int = Query(default=journal.DEFAULT_RUN_LIMIT, ge=1, le=200),
    event_limit: int = Query(default=journal.DEFAULT_EVENT_LIMIT, ge=1, le=2000),
) -> ApiEnvelope[ChatSessionItem]:
    actor = require_actor(request, project_id=project_id)
    with create_session_factory(request.app.state.engine).begin() as db:
        row, _ = _owned(db, actor, session_id, project_id)
        result = _session_item(db, row)
        runs, runs_truncated, events_truncated = journal.history_bounded(
            db,
            session_id,
            settings=request.app.state.settings,
            run_limit=run_limit,
            event_limit=event_limit,
        )
        result.runs = runs
        result.shares = shares.owned(db, row)
        response.headers["X-Chat-Runs-Truncated"] = "true" if runs_truncated else "false"
        response.headers["X-Chat-Events-Truncated"] = "true" if events_truncated else "false"
        return reply(request, result)


@router.get("")
def list_chat_sessions(
    request: Request,
    project_id: str = Query(min_length=1, max_length=48),
    lifecycle: Lifecycle = "active",
    search: str = Query("", max_length=128),
    page: int = Query(1, ge=1, le=1000000),
    page_size: int = Query(20, ge=1, le=100),
) -> ApiEnvelope[PaginatedData[ChatSessionItem]]:
    actor = require_actor(request, project_id=project_id)
    with read_snapshot(request.app.state.engine) as db:
        _project(db, actor, project_id)
        query = select(ChatSession).where(
            ChatSession.owner_user_id == actor.user.user_id,
            ChatSession.project_id == project_id,
            ChatSession.lifecycle == lifecycle,
        )
        if term := search.strip():
            literal = term.replace("/", "//").replace("%", "/%").replace("_", "/_")
            query = query.where(ChatSession.title.ilike(f"%{literal}%", escape="/"))
        query = query.order_by(
            ChatSession.pinned.desc(), ChatSession.updated_at.desc(), ChatSession.session_id.desc()
        )
        total, rows = scalar_page(db, query, (page - 1) * page_size, page_size)
        cache = {}
        items = [_session_item(db, row, cache) for row in rows]
        return reply(request, PaginatedData[ChatSessionItem].page_of(items, total, page, page_size))


@router.post("/{session_id}/share-preview")
def preview_chat_share(
    request: Request, session_id: str, payload: SharePreviewInput, project_id: str | None = None
) -> ApiEnvelope[SharePreview]:
    state = request.app.state
    actor, pid = _actor_scope(request, project_id)
    with _source_snapshot(state.engine) as db:
        row, project = _owned(db, actor, session_id, pid, write=False)
        _require_active_project(project)
        return reply(request, shares.preview(db, row, payload.message_id, state.settings))


@router.patch("/{session_id}")
def update_chat_session(
    request: Request, session_id: str, payload: UpdateChatSession, project_id: str | None = None
) -> ApiEnvelope[ChatSessionItem]:
    project_id = resolve_project_scope(request, project_id)
    actor = require_actor(request, project_id=project_id)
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
        pool = personal_models(
            state.engine, state.settings, actor=actor, selection=payload.configuration
        )
    with factory.begin() as db:
        row, project = _owned(db, actor, session_id, project_id, write=True)
        if len(payload.model_fields_set) != 1:
            raise AppError.invalid("VALIDATION_ERROR", "请指定一项会话变更")
        if payload.pinned is not None:
            row.require_active()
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
            row.require_active()
            if db.scalar(select(ChatRun.run_id).where(ChatRun.active_slot == session_id)):
                raise _busy()
            changes = _configuration(pool, project, payload.configuration)
            for field, value in changes.items():
                setattr(row, field, value)
            action = "chat_configured"
        else:
            raise AppError.invalid("VALIDATION_ERROR", "会话变更不能为空")
        if payload.pinned is None:
            row.updated_at = _utc_now(None)
        _audit(db, actor, request, action, row)
        result = _session_item(db, row)
        result.shares = shares.owned(db, row)
    cancel_runtime(state, stopped)
    for attempt in analyses:
        cancel_runtime(state, attempt)
    return reply(request, result)


@router.delete("/{session_id}")
def delete_chat_session(
    request: Request, session_id: str, project_id: str | None = None
) -> ApiEnvelope[ChatSessionItem]:
    actor = require_actor(request, project_id=project_id)
    with create_session_factory(request.app.state.engine).begin() as db:
        row, _ = _owned(db, actor, session_id, project_id, write=True)
        stopped = journal.cancel(db, session_id)
        from .analysis import interrupt

        analyses = interrupt(db, session_id)
        files = execution.check_session_deletion(db, session_id)
        result = _session_item(db, row)
        db.delete(row)
        _audit(db, actor, request, "chat_deleted", row)
    from semantica_agent.modules.query.result_export import cleanup

    for attempt in analyses:
        cancel_runtime(request.app.state, attempt)
    if files:
        cleanup(request.app.state.engine, request.app.state.settings, files)
    cancel_runtime(request.app.state, stopped)
    return reply(request, result)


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
    actor = require_actor(request, project_id=project_id)
    result = revalidate(request.app.state, actor, session_id, message_id, payload, project_id)
    return reply(request, result)


def _reader(db, request, sid, pid):
    _owned(db, require_actor(request, project_id=pid), sid, pid)


def _fingerprint(payload, versions=None):
    if versions is not None:
        payload = payload.model_copy(update={"active_personal_skill_versions": dict(versions)})
    return sha256(payload.model_dump_json().encode()).hexdigest()


def _prior(db, sid, payload, fingerprint):
    old = db.scalar(
        select(ChatRun)
        .options(*journal.WITHOUT_CLARIFICATION)
        .where(ChatRun.session_id == sid, ChatRun.client_request_id == payload.client_request_id)
    )
    if old and old.fingerprint != fingerprint:
        # Legacy rows used the original object key order. Try only the recorded
        # skill versions (at most five) and leave all ordered lists untouched.
        versions = payload.active_personal_skill_versions
        skills = (old.context_manifest or {}).get("skills", [])
        if versions and versions == {s["skill_id"]: s["version"] for s in skills}:
            if any(
                _fingerprint(payload, order) == old.fingerprint
                for order in permutations(versions.items())
            ):
                return old
        raise AppError.conflict("CHAT_IDEMPOTENCY_CONFLICT", "请求编号已用于其他内容")
    return old


def _busy():
    return AppError.conflict("CHAT_BUSY", "会话已有进行中的轮次")


def _start(request, sid, pid, payload):
    state = request.app.state
    factory = create_session_factory(state.engine)
    actor = require_actor(request, project_id=pid)
    versions = payload.active_personal_skill_versions
    fingerprint = _fingerprint(payload, sorted(versions.items()) if versions else None)
    with factory() as db:
        chat, _ = _owned(db, actor, sid, pid)
        if old := _prior(db, sid, payload, fingerprint):
            return old.run_id
        pid = chat.project_id
    if not payload.content.strip():
        raise AppError.invalid("CHAT_EMPTY", "请输入问题")
    pool = personal_models(state.engine, state.settings, actor=actor, selection=payload)
    with factory() as db:
        chat, project = _owned(db, actor, sid, pid)
        _configuration(pool, project, payload)
    if not getattr(state, "chat_sandbox", None):
        raise AppError.unavailable("CHAT_SANDBOX_UNAVAILABLE", "隔离运行环境未就绪")
    uid = actor.user.user_id
    view = read_release(state.engine, state.settings, pid, user_id=uid)
    try:
        with factory.begin() as db:
            chat, project = _owned(db, actor, sid, pid, write=True)
            chat.require_active()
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
            req = grants.sandbox_request(run, files, skills)
            from ..distillation.interaction_traces import start_web_trace

            db.add(run)
            start_web_trace(db, run, request.state.observation.trace_id)
            _audit(db, actor, request, "chat_sent", chat)
    except IntegrityError:
        with factory() as db:
            if old := _prior(db, sid, payload, fingerprint):
                return old.run_id
        raise _busy() from None
    launch(request, req, project.project_type)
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
    actor = require_actor(request, project_id=project_id)
    with create_session_factory(request.app.state.engine).begin() as db:
        chat, _ = _owned(db, actor, session_id, project_id, write=True)
        stopped = journal.cancel(db, session_id, payload.run_id)
        if stopped:
            _audit(db, actor, request, "chat_stopped", chat)
        result = journal.item(
            db, journal.find(db, session_id, payload.run_id), settings=request.app.state.settings
        )
    cancel_runtime(request.app.state, stopped)
    return reply(request, result)


upload_router = APIRouter(route_class=attachments.UploadRoute)


@upload_router.post("/{session_id}/attachments", status_code=201)
def upload_attachment(
    request: Request, session_id: str, file: UploadFile, project_id: str | None = None
) -> ApiEnvelope[AttachmentItem]:
    actor = require_actor(request, project_id=project_id)
    content = file.file.read(attachments.MAX_FILE + 1)
    with create_session_factory(request.app.state.engine).begin() as db:
        chat, _ = _owned(db, actor, session_id, project_id, write=True)
        item = attachments.create(db, chat, file.filename, content)
        _audit(db, actor, request, "chat_attachment_added", chat)
    return reply(request, item)


router.include_router(upload_router)


@router.get("/{session_id}/attachments")
def list_attachments(
    request: Request, session_id: str, project_id: str | None = None
) -> ApiEnvelope[Drafts]:
    with database_session(request.app.state.engine) as db:
        _reader(db, request, session_id, project_id)
        rows = db.execute(
            select(Draft.attachment_id, Draft.filename, Draft.media_type, Draft.size_bytes)
            .where(Draft.session_id == session_id)
            .order_by(Draft.created_at, Draft.attachment_id)
        )
        return reply(request, Drafts(items=[AttachmentItem.model_validate(r) for r in rows]))


@router.delete("/{session_id}/attachments/{attachment_id}")
def delete_attachment(
    request: Request, session_id: str, attachment_id: str, project_id: str | None = None
) -> ApiEnvelope[AttachmentItem]:
    actor = require_actor(request, project_id=project_id)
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
        return reply(request, AttachmentItem.model_validate(row))


share_router = APIRouter(prefix="/api/v1/chat/shares", tags=["chat"])


@share_router.get("/{share_id}")
def read_share(
    request: Request, share_id: str, project_id: str | None = None
) -> ApiEnvelope[ShareItem]:
    actor, scope = _actor_scope(request, project_id)
    with database_session(request.app.state.engine) as db:
        item, _, _ = shares.access(db, actor, share_id, scope)
        return reply(request, item)


@share_router.delete("/{share_id}")
def revoke_share(
    request: Request, share_id: str, project_id: str | None = None
) -> ApiEnvelope[ShareItem]:
    actor, scope = _actor_scope(request, project_id)
    with create_session_factory(request.app.state.engine).begin() as db:
        item, source, _ = shares.access(db, actor, share_id, scope, operation="revoke")
        _audit(db, actor, request, "chat_share_revoked", source)
        return reply(request, item)


@share_router.post("/{share_id}/clone", status_code=201)
def clone_share(
    request: Request, share_id: str, payload: ChatConfiguration, project_id: str | None = None
) -> ApiEnvelope[ChatSessionItem]:
    actor, scope = _actor_scope(request, project_id)
    state = request.app.state
    factory = create_session_factory(state.engine)
    with factory() as db:
        snapshot, _, _ = shares.access(db, actor, share_id, scope)
    pool = personal_models(state.engine, state.settings, actor=actor, selection=payload)
    with factory.begin() as db:
        project = _project(db, actor, snapshot.project_id, write=True)
        item, _, run = shares.access(db, actor, share_id, project.project_id, operation="clone")
        summary = shares.copy_summary(db, item, run)
        return _insert_session(db, request, actor, project, pool, payload, summary)


@router.get("/{session_id}/messages/{message_id}/queries")
def message_queries(
    request: Request, session_id: str, message_id: str, project_id: str | None = None
) -> ApiEnvelope[execution.Queries]:
    project_id = resolve_project_scope(request, project_id)
    actor = require_actor(request, project_id=project_id)
    return reply(
        request, execution.history(request.app.state, actor, session_id, message_id, project_id)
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
    actor = require_actor(request, project_id=project_id)
    result = execution.confirm(
        request.app.state, actor, session_id, message_id, project_id, payload
    )
    return reply(request, result)
