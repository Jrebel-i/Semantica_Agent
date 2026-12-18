"""Owner-scoped reports, explicit review of both queries, and safe retries."""

import json
from uuid import uuid4

from fastapi import APIRouter, Query, Request
from sqlalchemy import func, select

from semantica_agent.core.envelope import ApiEnvelope, PaginatedData
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.builds.models import CurrentRelease
from semantica_agent.modules.builds.policy import digest
from semantica_agent.modules.builds.usecases import current_id
from semantica_agent.modules.builds.views import read_release
from semantica_agent.modules.chat.models import ChatConfiguration
from semantica_agent.modules.chat.router import _actor, _build, _configuration
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.usecases import _utc_now
from semantica_agent.modules.jobs.usecases import SubmitJobInput, submit_job_in_session
from semantica_agent.modules.query.execution import evaluation_target
from semantica_agent.modules.workspace.model_pool import _binding_ref, _credential, personal_models

from . import cases, run_queries
from .router import _reply, _uid
from .runs import (
    KIND,
    Batch,
    Confirm,
    EvalReport,
    EvalSummary,
    Start,
    Task,
    missing,
    report,
    summaries,
    unavailable,
)
from .tickets import authorize

router = APIRouter(prefix="/api/v1/eval/{project_id}/runs", tags=["evaluation"])
ITEM = "/{run_id}/cases/{case_id}"


def snapshot(state, db, actor, project, config, view):
    pid = project.project_id
    require_permission(actor, "ask:chat", project_id=pid)
    pool = personal_models(state.engine, state.settings, actor=actor)
    _configuration(pool, project, config)
    runner = next(r for r in pool.runners if r.agent_id == config.agent_runner)
    model = next(m for m in runner.models if m.model_id == config.model_id)
    if not state.settings.chat_sandbox or current_id(db, pid) != view.release_id:
        raise unavailable()
    target = evaluation_target(state.settings, actor.user.user_id)
    return dict(
        agent_runner=config.agent_runner,
        model_id=config.model_id,
        release_id=view.release_id,
        backend=view.storage_backend,
        data_version=state.settings.evaluation_data_version or "unconfigured",
        configured=bool(target),
        target=target,
        k=8,
        build=_build(db, state.settings, config.agent_runner),
        binding=_binding_ref(_credential(db, actor.user.user_id)),
        model=model.model_dump(),
        project_type=project.project_type,
    )


def enqueue(db, batch, task):
    job = submit_job_in_session(
        db,
        SubmitJobInput(
            project_id=batch.project_id,
            kind=KIND,
            dedupe_key=task.turn_id + ("-compare" if task.execution_ids else "-infer"),
            payload=dict(run_id=batch.run_id, case_id=task.case_id),
        ),
        user_id=batch.user_id,
    )
    task.job_id = job.job_id
    db.add(task)


def owned(db, pid, uid, rid):
    batch = db.get(Batch, rid)
    if not batch or (batch.project_id, batch.user_id) != (pid, uid):
        raise missing()
    return batch


def snapshot_changed():
    return AppError(
        status_code=409,
        code="EVAL_SNAPSHOT_CHANGED",
        message="评测题目修订或发布版本已变化，请刷新确认后再执行",
    )


@router.post("")
def start(request: Request, project_id: str, payload: Start) -> ApiEnvelope[EvalReport]:
    state = request.app.state
    factory = create_session_factory(state.engine)
    uid = _uid(request, project_id)
    rid = digest(json.dumps([project_id, uid, payload.client_request_id]))[:32]
    # Preserve legacy request fingerprints when callers omit both preconditions.
    omitted = {
        key
        for key in ("expected_case_revisions", "expected_release_id")
        if getattr(payload, key) is None
    }
    canonical = (
        payload.model_copy(
            update={
                "expected_case_revisions": dict(sorted(payload.expected_case_revisions.items()))
            }
        )
        if payload.expected_case_revisions is not None
        else payload
    )
    fingerprint = digest(canonical.model_dump_json(exclude=omitted))
    with factory.begin() as db:
        authorize(db, uid, project_id, "eval:manage", write=False)
        old = db.get(Batch, rid)
        if old:
            if old.fingerprint != fingerprint:
                raise unavailable()
            return _reply(request, report(db, old, state.settings))
    actor = _actor(request)
    require_permission(actor, "ask:chat", project_id=project_id)
    try:
        view = read_release(state.engine, state.settings, project_id, user_id=uid)
    except AppError as exc:
        if payload.expected_release_id is not None and exc.code == "RELEASE_NOT_FOUND":
            raise snapshot_changed() from exc
        raise
    config = ChatConfiguration(agent_runner=payload.agent_runner, model_id=payload.model_id)
    with factory.begin() as db:
        project, _ = authorize(db, uid, project_id, "eval:manage")
        batch = db.get(Batch, rid)
        if batch:
            if batch.fingerprint != fingerprint:
                raise unavailable()
        else:
            # authorize holds the project lock shared with case imports and edits.
            # Pin the publication pointer until the batch and its outbox rows commit.
            pointer = db.get(CurrentRelease, project_id, with_for_update=True)
            if (
                not pointer
                or pointer.release_id != view.release_id
                or (
                    payload.expected_release_id is not None
                    and pointer.release_id != payload.expected_release_id
                )
            ):
                raise snapshot_changed()
            try:
                rows = cases.select_enabled(db, project_id, payload.case_ids)
            except AppError as exc:
                if payload.expected_case_revisions is not None and exc.code == "INVALID_CASE":
                    raise snapshot_changed() from exc
                raise
            if payload.expected_case_revisions is not None and payload.expected_case_revisions != {
                row.case_id: row.revision for row in rows
            }:
                raise snapshot_changed()
            if not 1 <= len(rows) <= 100:
                raise cases.invalid()
            batch = Batch(
                run_id=rid,
                user_id=uid,
                project_id=project_id,
                fingerprint=fingerprint,
                snapshot=snapshot(state, db, actor, project, config, view),
                created_at=_utc_now(),
                login_id=actor.session_id,
            )
            db.add(batch)
            db.flush()
            for row in rows:
                task = Task(
                    run_id=rid,
                    case_id=row.case_id,
                    revision=row.revision,
                    status="queued",
                    report={},
                    execution_ids=[],
                    turn_id=uuid4().hex,
                )
                enqueue(db, batch, task)
            db.flush()
        return _reply(request, report(db, batch, state.settings))


@router.get("")
def history(
    request: Request,
    project_id: str,
    page: int = Query(1, ge=1, le=1000000),
    page_size: int = Query(20, ge=1, le=100),
) -> ApiEnvelope[PaginatedData[EvalSummary]]:
    uid = _uid(request, project_id)
    with create_session_factory(request.app.state.engine)() as db:
        authorize(db, uid, project_id, "eval:manage", write=False)
        filters = (Batch.user_id == uid, Batch.project_id == project_id)
        total = db.scalar(select(func.count()).select_from(Batch).where(*filters))
        rows = db.scalars(
            select(Batch)
            .where(*filters)
            .order_by(Batch.created_at.desc(), Batch.run_id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        items = summaries(db, list(rows))
        return _reply(
            request,
            PaginatedData[EvalSummary](
                items=items,
                total=total,
                page=page,
                page_size=page_size,
                total_pages=(total + page_size - 1) // page_size,
            ),
        )


@router.get("/{run_id}")
def detail(request: Request, project_id: str, run_id: str) -> ApiEnvelope[EvalReport]:
    uid = _uid(request, project_id)
    with create_session_factory(request.app.state.engine).begin() as db:
        batch = owned(db, project_id, uid, run_id)
        authorize(db, uid, project_id, "eval:manage", write=False)
        return _reply(request, report(db, batch, request.app.state.settings))


def _act(request, pid, rid, key, confirm):
    state = request.app.state
    uid = _uid(request, pid)
    with create_session_factory(state.engine).begin() as db:
        project, actor = authorize(db, uid, pid, "eval:manage")
        require_permission(actor, "ask:chat", project_id=pid)
        batch = owned(db, pid, uid, rid)
        task = db.get(Task, (rid, key), with_for_update=True)
        if not task:
            raise missing()
        before = report(db, batch, state.settings)
        item = next(i for i in before.items if i.case_id == key)
        if confirm:
            if (task.report.get("query") or {}).get("token") != confirm.token:
                raise unavailable()
            if task.execution_ids:
                return _reply(request, before)
            if not item.query:
                raise unavailable()
            task.execution_ids = run_queries.confirm(state, db, uid, task.turn_id, confirm.token)
            task.status = "querying"
        else:
            if not item.retryable:
                raise unavailable()
            live = _actor(request)
            view = read_release(state.engine, state.settings, pid, user_id=uid)
            scope = batch.snapshot
            config = ChatConfiguration(
                agent_runner=scope["agent_runner"], model_id=scope["model_id"]
            )
            if snapshot(state, db, live, project, config, view) != scope:
                raise unavailable()
            task.turn_id = uuid4().hex
            task.status = "queued"
            task.report = {"login_id": live.session_id}
        enqueue(db, batch, task)
        db.flush()
        return _reply(request, report(db, batch, state.settings))


@router.post(ITEM + "/confirm")
def confirm(
    request: Request, project_id: str, run_id: str, case_id: str, payload: Confirm
) -> ApiEnvelope[EvalReport]:
    return _act(request, project_id, run_id, case_id, payload)


@router.post(ITEM + "/retry")
def retry(request: Request, project_id: str, run_id: str, case_id: str) -> ApiEnvelope[EvalReport]:
    return _act(request, project_id, run_id, case_id, None)
