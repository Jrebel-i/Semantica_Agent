"""Owner-only contribution receipts, independent of the lifetime of MCP sessions."""

import json
from contextlib import ExitStack
from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import select

from semantica_agent.core.envelope import ApiEnvelope
from semantica_agent.core.errors import AppError
from semantica_agent.core.request_context import reply, resolve_project_scope
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.builds.models import Build
from semantica_agent.modules.distillation.evolution_models import CliEvolutionClue as Clue
from semantica_agent.modules.distillation.evolution_models import EvolutionCase as Case
from semantica_agent.modules.distillation.evolution_models import EvolutionCaseSignal as Link
from semantica_agent.modules.distillation.evolution_models import EvolutionRevisionSource as Source
from semantica_agent.modules.distillation.evolution_models import EvolutionSignal as Signal
from semantica_agent.modules.distillation.evolution_models import ZoneCCommitGroupMember as Member
from semantica_agent.modules.distillation.feedback import checked
from semantica_agent.modules.distillation.models import DistillationProposal as Proposal
from semantica_agent.modules.distillation.models import DistillationRevision as Revision
from semantica_agent.modules.iam.dependencies import require_actor
from semantica_agent.modules.iam.usecases import _utc_now
from semantica_agent.modules.mcp.feedback_context import bind_owner
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.warehouse.publication import lock_project

router = APIRouter(prefix="/api/v1/chat/cli-contributions", tags=["chat"])


class CliContributionReceipt(BaseModel):
    clue_id: str
    project_id: str
    stage: Literal[
        "captured", "clustered", "drafted", "in_review", "sealed_or_committed", "published"
    ]
    state: Literal["ACTIVE", "REVOKED"]
    selected_ref: str | None
    created_at: datetime
    consent_version: int
    revoked_at: datetime | None
    reason: str | None


class Revocation(BaseModel):
    reason: str = Field(default="本人撤回", min_length=1, max_length=256)


def _scope(request, project_id):
    pid = resolve_project_scope(request, project_id)
    actor = require_actor(request, project_id=pid)
    factory = create_session_factory(request.app.state.engine)
    if pid:
        projects = [pid]
    elif "admin:platform" in actor.user.permissions:
        with factory() as db:
            projects = list(db.scalars(select(Project.project_id).filter_by(status="active")))
    else:
        projects = [
            p["project_id"]
            for p in actor.authorized_projects
            if "ask:chat" in p.get("effective_permissions", [])
        ]
    return factory, actor.user.user_id, projects


def _links(db, clue):
    pid = clue.project_id
    signals = list(
        db.scalars(
            select(Signal)
            .filter_by(project_id=pid, source_ref=clue.clue_id)
            .order_by(Signal.signal_id)
        )
    )
    ids = [s.signal_id for s in signals]
    cases = list(
        db.scalars(
            select(Case)
            .where(
                Case.project_id == pid,
                Link.project_id == pid,
                Link.case_id == Case.case_id,
                Link.signal_id.in_(ids),
            )
            .order_by(Case.case_id)
        ).unique()
    )
    sources = select(Source.revision_id).where(
        Source.project_id == pid, (Source.source_id == clue.clue_id) | Source.signal_id.in_(ids)
    )
    pairs = list(
        db.execute(
            select(Proposal, Revision)
            .where(
                Proposal.project_id == pid,
                Revision.project_id == pid,
                Revision.proposal_id == Proposal.proposal_id,
                Revision.revision_id.in_(sources),
            )
            .order_by(Proposal.proposal_id)
        )
    )
    from semantica_agent.modules.builds.views import approval_refs

    stage = "clustered" if cases or signals else "captured"
    linked = {(p.proposal_id, r.revision) for p, r in pairs}
    if linked:
        history = db.scalars(
            select(Build.manifest)
            .where(
                Build.project_id == pid, Build.release_id.is_not(None), Build.stage == "published"
            )
            .order_by(Build.job_id)
        )
        if any(linked.intersection(approval_refs(json.loads(manifest))) for manifest in history):
            return "published", signals, cases, pairs
    for p, r in pairs:
        if p.committed_revision == r.revision or db.scalar(
            select(Member.group_id)
            .filter_by(project_id=pid, revision_id=r.revision_id)
            .where(Member.state.in_(("SEALED", "COMMITTED")))
        ):
            stage = "sealed_or_committed"
        elif stage not in ("published", "sealed_or_committed"):
            stage = (
                "in_review"
                if p.status in ("pending_review", "approved") or stage == "in_review"
                else "drafted"
            )
    return stage, signals, cases, pairs


def _receipt(db, clue):
    context = json.loads(clue.context_json)
    return dict(
        clue_id=clue.clue_id,
        project_id=clue.project_id,
        stage=context.get("revoked_stage") or _links(db, clue)[0],
        state=clue.state,
        selected_ref=clue.selected_ref,
        created_at=clue.created_at,
        consent_version=clue.consent_version,
        revoked_at=clue.revoked_at,
        reason=context.get("revocation_reason"),
    )


@router.get("")
def contributions(
    request: Request, response: Response, project_id: str | None = None
) -> ApiEnvelope[list[CliContributionReceipt]]:
    response.headers["Cache-Control"] = "no-store"
    factory, uid, projects = _scope(request, project_id)
    result = []
    for pid in projects:
        with factory() as db, bind_owner(db, pid, uid):
            result.extend(
                _receipt(db, c)
                for c in db.scalars(
                    select(Clue)
                    .filter_by(project_id=pid, user_id=uid)
                    .order_by(Clue.created_at.desc())
                )
            )
    return reply(request, result)


def _withdraw(db, clue, reason):
    stage, signals, cases, pairs = _links(db, clue)
    now = _utc_now()
    clue.state = "REVOKED"
    clue.revoked_by_user_id = clue.user_id
    clue.revoked_at = now
    clue.consent_version += 1
    clue.context_json = json.dumps(
        dict(revoked_stage=stage, revocation_reason=checked(reason, 256))
    )
    for signal in signals:
        signal.payload_json = json.dumps({"revoked": True, "consent_version": clue.consent_version})
        signal.redacted_summary = None
    for case in cases:
        case.generation += 1
        case.disposition = "SOURCE_REVOKED"
        case.updated_at = now
        if case.state not in ("CLOSED", "VERIFIED_RESOLVED"):
            case.state = "NEEDS_REVIEW"
    db.flush()
    for p, r in pairs:
        if p.current_revision == r.revision:
            p.commit_error_code = "SOURCE_REVOKED"
            p.updated_at = now
            if p.committed_revision != r.revision and not p.commit_job_id:
                p.status = "rejected"
                p.rejected_revision = r.revision
                p.rejected_at = now
                p.rejected_reason = "贡献已撤回，请重新核验来源"
                for linked_case in db.scalars(
                    select(Case)
                    .filter_by(project_id=clue.project_id, active_proposal_id=p.proposal_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                ):
                    linked_case.active_proposal_id = None
                    linked_case.generation += 1
                    linked_case.updated_at = now
    # Keep immutable revision-source links. Pinned reads and rollback re-evaluate
    # consent for the exact release instead of disabling a replacement definition.


@router.post("/{clue_id}/revoke")
def revoke(
    request: Request,
    response: Response,
    clue_id: str,
    payload: Revocation | None = None,
    project_id: str | None = None,
) -> ApiEnvelope[CliContributionReceipt]:
    response.headers["Cache-Control"] = "no-store"
    factory, uid, projects = _scope(request, project_id)
    for pid in projects:
        with factory.begin() as db, ExitStack() as scopes:
            lock_project(db, pid)
            scopes.enter_context(bind_owner(db, pid, uid))
            clue = db.scalar(
                select(Clue)
                .filter_by(project_id=pid, user_id=uid, clue_id=clue_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if clue:
                if clue.state == "ACTIVE":
                    _withdraw(db, clue, (payload or Revocation()).reason)
                return reply(request, _receipt(db, clue))
    raise AppError.not_found("CLUE_NOT_FOUND", "贡献线索不存在")
