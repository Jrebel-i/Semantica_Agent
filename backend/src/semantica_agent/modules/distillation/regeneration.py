"""S11 review previews never write the proposal, a revision or the C repository."""

from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import JSON, ForeignKey, Index, String, select
from sqlalchemy.orm import Mapped, mapped_column

from semantica_agent.core.envelope import ApiEnvelope
from semantica_agent.core.errors import AppError
from semantica_agent.db.base import Base
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.jobs.usecases import SubmitJobInput, submit_job_in_session

from .feedback import checked, digest, project_lock
from .feedback_router import authorized, reply
from .models import DistillationProposal, DistillationRevision
from .usecases import PatchDraftRequest

KIND = "distillation.regenerate"
PATH = "/api/v1/distillation/{project_id}/items/{proposal_id}/re-reason"
router = APIRouter(tags=["distillation"])


class Regeneration(Base):
    __tablename__ = "distillation_regenerations"
    __table_args__ = (Index("ix_regen_proposal", "project_id", "proposal_id", "sequence"),)
    sequence: Mapped[int] = mapped_column(primary_key=True)
    preview_id: Mapped[str] = mapped_column(String(32), unique=True)
    project_id: Mapped[str] = mapped_column(String(64))
    proposal_id: Mapped[str] = mapped_column(ForeignKey("distillation_proposals.proposal_id"))
    revision: Mapped[int]
    job_id: Mapped[str] = mapped_column(ForeignKey("background_jobs.job_id"), unique=True)
    source_digest: Mapped[str] = mapped_column(String(64))
    expert_hint: Mapped[str] = mapped_column(String(400))
    draft: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    draft_digest: Mapped[str | None] = mapped_column(String(64))
    error_code: Mapped[str | None] = mapped_column(String(64))


class Regenerate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    expected_revision: int = Field(ge=1)
    expert_hint: str = Field(default="", max_length=400)


class Preview(BaseModel):
    preview_id: str
    status: Literal["queued", "ready", "failed"]
    revision: int
    draft: PatchDraftRequest | None
    error_code: str | None


def stale():
    return AppError(
        status_code=409, code="REGENERATION_STALE", message="提案、来源或证据已变化，请重新核对"
    )


def context(db, pid, proposal_id, uid, *, reading=False):
    from semantica_agent.modules.iam.authz import require_permission
    from semantica_agent.modules.iam.usecases import resolve_job_actor

    from .regeneration_sources import verify_documents

    actor = resolve_job_actor(db, user_id=uid, job_id="regeneration")
    for perm in ("distill:manage", "ask:chat"):
        require_permission(actor, perm, project_id=pid)
    from .synthesis_locks import prepare

    prepare(db, pid, {proposal_id}, preview=reading)
    prior = db.scalar(
        select(DistillationRevision)
        .join(
            DistillationProposal,
            (DistillationProposal.proposal_id == DistillationRevision.proposal_id)
            & (DistillationProposal.current_revision == DistillationRevision.revision),
        )
        .where(
            DistillationRevision.project_id == pid, DistillationRevision.proposal_id == proposal_id
        )
    )
    project = project_lock(db, pid, uid, "distill:manage", "ask:chat")
    proposal = db.scalar(
        select(DistillationProposal)
        .where(
            DistillationProposal.project_id == pid, DistillationProposal.proposal_id == proposal_id
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if not proposal:
        raise AppError(status_code=404, code="DISTILL_PROPOSAL_NOT_FOUND", message="未找到提案")
    revision = db.scalar(
        select(DistillationRevision).where(
            DistillationRevision.project_id == pid,
            DistillationRevision.proposal_id == proposal_id,
            DistillationRevision.revision == proposal.current_revision,
        )
    )
    if not revision or revision is not prior:
        raise stale()
    from .synthesis_preview import latest_preview

    if not reading or not latest_preview(db, proposal):
        verify_documents(db, pid, revision)
    return project, proposal, revision


def latest(db, proposal):
    return db.scalar(
        select(Regeneration)
        .where(
            Regeneration.project_id == proposal.project_id,
            Regeneration.proposal_id == proposal.proposal_id,
            Regeneration.revision == proposal.current_revision,
        )
        .order_by(Regeneration.sequence.desc())
        .limit(1)
    )


def _view(db, row):
    code = row.error_code
    if (
        not code
        and not row.draft
        and db.get(BackgroundJob, row.job_id).state not in ("queued", "pending_dispatch", "running")
    ):
        code = "REGENERATION_INTERRUPTED"
    return Preview(
        preview_id=row.preview_id,
        revision=row.revision,
        draft=row.draft,
        error_code=code,
        status="failed" if code else "ready" if row.draft else "queued",
    )


@router.post(PATH)
def start(
    request: Request, project_id: str, proposal_id: str, payload: Regenerate
) -> ApiEnvelope[Preview]:
    from .regeneration_sources import source

    uid = authorized(request, project_id).user.user_id
    hint = checked(payload.expert_hint, 400) if payload.expert_hint else ""
    with create_session_factory(request.app.state.engine).begin() as db:
        if db.get_bind().dialect.name == "sqlite":
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        project, proposal, rev = context(db, project_id, proposal_id, uid)
        if rev.revision != payload.expected_revision:
            raise stale()
        from .synthesis_preview import latest_preview

        if latest_preview(db, proposal):
            raise AppError(
                status_code=409,
                code="SYNTHESIS_PREVIEW_PENDING",
                message="当前修订已有知识归并预览，请先审阅",
            )
        _, signature = source(db, project, proposal, rev)
        previous = latest(db, proposal)
        if previous and _view(db, previous).status == "queued":
            if previous.expert_hint != hint or previous.source_digest != signature:
                raise stale()
            return reply(request, _view(db, previous))
        preview_id = uuid4().hex
        job = submit_job_in_session(
            db,
            SubmitJobInput(
                project_id=project_id,
                kind=KIND,
                dedupe_key=preview_id,
                payload={"preview_id": preview_id},
                max_attempts=1,
            ),
            user_id=uid,
        )
        row = Regeneration(
            preview_id=preview_id,
            project_id=project_id,
            proposal_id=proposal_id,
            revision=rev.revision,
            job_id=job.job_id,
            source_digest=signature,
            expert_hint=hint,
        )
        db.add(row)
        return reply(request, _view(db, row))


@router.get(PATH)
def get(request: Request, project_id: str, proposal_id: str) -> ApiEnvelope[Preview | None]:
    uid = authorized(request, project_id).user.user_id
    with create_session_factory(request.app.state.engine).begin() as db:
        project, proposal, rev = context(db, project_id, proposal_id, uid, reading=True)
        from .synthesis_preview import checked_preview, latest_preview

        synthesis = latest_preview(db, proposal)
        if synthesis:
            draft = checked_preview(
                db,
                proposal,
                rev,
                synthesis.preview_id,
                user_id=uid,
                settings=request.app.state.settings,
            )
            return reply(
                request,
                Preview(
                    preview_id=synthesis.preview_id,
                    revision=rev.revision,
                    status="ready",
                    draft=draft,
                    error_code=None,
                ),
            )
        row = latest(db, proposal)
        if row and row.draft:
            validate_preview(
                db,
                project,
                proposal,
                rev,
                row.preview_id,
                user_id=uid,
                settings=request.app.state.settings,
            )
        return reply(request, _view(db, row) if row else None)


def validate_preview(
    db, project, proposal, revision, preview_id, *, user_id, settings, adopt=False
) -> PatchDraftRequest:
    if preview_id.startswith("synth_"):
        from .synthesis_preview import checked_preview

        return checked_preview(
            db, proposal, revision, preview_id, user_id=user_id, settings=settings, adopt=adopt
        )

    from .regeneration_sources import source

    row = latest(db, proposal)
    if not row or row.preview_id != preview_id or row.error_code or not row.draft:
        raise stale()
    _, signature = source(db, project, proposal, revision)
    if signature != row.source_digest or row.draft_digest != digest(
        signature, row.preview_id, row.draft
    ):
        raise stale()
    return PatchDraftRequest.model_validate(row.draft)


def ready(db, row, payload):
    return bool(
        db.scalar(
            select(Regeneration.preview_id).where(
                Regeneration.preview_id == payload.get("preview_id"),
                Regeneration.job_id == row.job_id,
                Regeneration.project_id == row.project_id,
            )
        )
    )


def execute(engine, settings, job):
    from .regeneration_worker import run

    return run(engine, settings, job)
