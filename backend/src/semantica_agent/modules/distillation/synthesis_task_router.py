"""S16 active migration and project-scoped task history."""

from collections import Counter
from datetime import datetime

from fastapi import APIRouter, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.orm import load_only

from semantica_agent.core.envelope import ApiEnvelope, PaginatedData
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory, scalar_page

from .evidence_ledger import Run
from .evidence_sources import reauthorize
from .migration_readability import (
    MigrationAssetSummary,
    task_asset_summaries,
    verification_summaries,
)
from .synthesis_control import actions
from .synthesis_records import verify_run_origin
from .synthesis_review import migration_outcome, proposal_outcomes, review_history
from .synthesis_router import ROOT as RUN_ROOT
from .synthesis_router import SynthesisRunDetail, _actor, _reply, run_detail
from .synthesis_tasks import (
    MigrationPreview,
    MigrationReceipt,
    MigrationScope,
    StartMigration,
    Task,
    authorize,
    preview,
    start,
)

router = APIRouter(tags=["distillation"])
ROOT = "/api/v1/distillation/{project_id}/synthesis-tasks"


class MigrationTaskSummary(BaseModel):
    asset_summary: MigrationAssetSummary | None = None
    task_id: str
    mode: str
    release_id: str
    total: int
    merged: int
    blocked: int
    outcomes: dict[str, int] = Field(default_factory=dict)
    created_at: datetime


def _args(request, project_id):
    actor = _actor(request, project_id)
    state = request.app.state
    return state.engine, state.settings, project_id, actor.user.user_id


@router.post(ROOT + "/preview")
def preview_migration(
    request: Request, response: Response, project_id: str, body: MigrationScope
) -> ApiEnvelope[MigrationPreview]:
    result, *_ = preview(*_args(request, project_id), body)
    return _reply(request, response, result)


@router.post(ROOT)
def start_migration(
    request: Request, response: Response, project_id: str, body: StartMigration
) -> ApiEnvelope[MigrationReceipt]:
    return _reply(request, response, start(*_args(request, project_id), body))


@router.get(ROOT)
def migration_tasks(
    request: Request,
    response: Response,
    project_id: str,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
) -> ApiEnvelope[PaginatedData[MigrationTaskSummary]]:
    engine, _, pid, user = _args(request, project_id)
    with create_session_factory(engine).begin() as db:
        authorize(db, pid, user)
        stmt = (
            select(Task)
            .filter_by(project_id=pid)
            .options(load_only(Task.task_id, Task.mode, Task.frozen, Task.created_at))
            .order_by(Task.created_at.desc(), Task.task_id)
        )
        total, tasks = scalar_page(db, stmt, (page - 1) * page_size, page_size)
        phases = {task.task_id: Counter() for task in tasks}
        outcomes = {task.task_id: Counter() for task in tasks}
        if phases:
            grouped = (
                Run.task_id,
                Run.phase,
                Run.source,
                Run.proposal_id,
                Run.blocker,
                Run.blocker_kind,
            )
            counts = db.execute(
                select(*grouped, func.count().label("amount"))
                .where(Run.project_id == pid, Run.task_id.in_(phases))
                .group_by(*grouped)
            ).all()
            proposals = proposal_outcomes(db, pid, {r.proposal_id for r in counts if r.proposal_id})
            for row in counts:
                phases[row.task_id][row.phase] += row.amount
                outcomes[row.task_id][migration_outcome(row, proposals)] += row.amount
        summaries = task_asset_summaries(db, pid, phases, settings=request.app.state.settings)
        items = [
            MigrationTaskSummary(
                asset_summary=summaries[task.task_id],
                task_id=task.task_id,
                mode=task.mode,
                release_id=task.frozen["release_id"],
                outcomes=outcomes[task.task_id],
                total=sum(phases[task.task_id].values()),
                merged=phases[task.task_id].get("merged", 0),
                blocked=phases[task.task_id].get("blocked", 0),
                created_at=task.created_at,
            )
            for task in tasks
        ]
        return _reply(request, response, PaginatedData.page_of(items, total, page, page_size))


@router.get(ROOT + "/{task_id}")
def migration_runs(
    request: Request,
    response: Response,
    project_id: str,
    task_id: str,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
) -> ApiEnvelope[PaginatedData[SynthesisRunDetail]]:
    engine, settings, pid, user = _args(request, project_id)
    with create_session_factory(engine).begin() as db:
        from .synthesis_locks import lock_scope, prepare

        ids = set(
            db.scalars(
                select(Run.proposal_id)
                .filter_by(project_id=pid, task_id=task_id)
                .where(Run.proposal_id.is_not(None))
            )
        )
        prepare(db, pid, ids)
        lock_scope(db, pid, ids, read=True)
        task = db.scalar(select(Task).filter_by(project_id=pid, task_id=task_id))
        if not task:
            raise AppError.not_found("SYNTHESIS_TASK_NOT_FOUND", "未找到该迁移任务")
        reauthorize(db, user_id=user, settings=settings, frozen=task.frozen)
        stmt = (
            select(Run)
            .filter_by(project_id=pid, task_id=task_id)
            .order_by(Run.target, Run.run_id)
            .with_for_update(read=True)
        )

        total, runs = scalar_page(db, stmt, (page - 1) * page_size, page_size)
        items = []
        proposals = proposal_outcomes(db, pid, {r.proposal_id for r in runs if r.proposal_id})
        histories = review_history(db, runs)
        receipts = verification_summaries(db, runs, settings=settings)
        for run in runs:
            verify_run_origin(db, run, user)
            items.append(
                run_detail(db, run, proposals=proposals, histories=histories, receipts=receipts)
            )
        return _reply(request, response, PaginatedData.page_of(items, total, page, page_size))


class RunReference(BaseModel):
    synthesis_run_id: str
    version: int


class RecoveryReference(RunReference):
    available_actions: list[str]


class TaskReferences(BaseModel):
    items: list[RecoveryReference]


def _recovery_actions(db, run, user):
    # Queued and pausing both forbid reanalysis. No other action can bypass a stale snapshot.
    if "reanalyze" not in actions(run.phase) or run.frozen.get("project_id") != run.project_id:
        return []
    try:
        verify_run_origin(db, run, user, latest=True)
    except AppError as exc:
        if exc.status_code != 409:
            raise
        return []
    return ["reanalyze"]


@router.get(ROOT + "/{task_id}/references")
def migration_references(
    request: Request, response: Response, project_id: str, task_id: str
) -> ApiEnvelope[TaskReferences]:
    """Return opaque recovery handles without disclosing expired source contents."""
    engine, _, pid, user = _args(request, project_id)
    with create_session_factory(engine).begin() as db:
        authorize(db, pid, user)
        rows = db.scalars(
            select(Run).filter_by(project_id=pid, task_id=task_id).order_by(Run.run_id)
        )
        refs = [
            RecoveryReference(
                synthesis_run_id=run.run_id,
                version=run.version,
                available_actions=_recovery_actions(db, run, user),
            )
            for run in rows
        ]
        if not refs:
            raise AppError.not_found("SYNTHESIS_TASK_NOT_FOUND", "未找到该迁移任务")
        return _reply(request, response, TaskReferences(items=refs))


class ExcludeEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    expected_version: int = Field(ge=1)
    reason: str = Field(min_length=4, max_length=512)
    idempotency_key: str = Field(pattern=r"^[a-zA-Z0-9._:-]{1,128}$")


@router.post(RUN_ROOT + "/evidence/{fingerprint}/exclude")
def exclude_evidence(
    request: Request,
    response: Response,
    project_id: str,
    synthesis_run_id: str,
    fingerprint: str,
    body: ExcludeEvidence,
) -> ApiEnvelope[RunReference]:
    from .synthesis_tasks import exclude

    data = exclude(*_args(request, project_id), synthesis_run_id, fingerprint, body)
    return _reply(request, response, RunReference.model_validate(data))
