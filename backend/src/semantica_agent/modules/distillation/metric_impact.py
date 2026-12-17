"""An explicit S11 decision is independent of the success of a proposal/build."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.builds.impacts import cause, entries, execution_digest, save
from semantica_agent.modules.builds.models import Build, CurrentRelease
from semantica_agent.modules.builds.policy import baseline
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.usecases import _as_utc, _record_audit, _utc_now, resolve_job_actor
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.warehouse.publication import lock_project

from .models import DistillationProposal, DistillationRevision
from .usecases import verify_review_evidence


class ImpactDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    release_id: str
    ref: str = Field(pattern=r"^metric:[a-z][a-z0-9_]*__[a-z][a-z0-9_]*$", max_length=192)
    revision: int = Field(ge=1)
    evidence_sha256: str = Field(pattern="^[a-f0-9]{64}$")
    cause_code: Literal["business_conflict", "missing_exception", "deprecated", "unknown"]
    recovery_for: str | None = Field(default=None, pattern="^[a-f0-9]{64}$")


class CoverageImpact(BaseModel):
    model_config = ConfigDict(extra="forbid")
    release_id: str
    ref: str = Field(pattern=r"^metric:[a-z][a-z0-9_]*__[a-z][a-z0-9_]*$", max_length=192)
    version: int = Field(ge=1)
    fingerprint: str = Field(pattern="^[a-f0-9]{64}$")
    cause_code: Literal["business_conflict", "missing_exception", "unknown"]


def coverage_trigger(db, settings, actor, pid, run_id, payload, changed):
    from .evidence_ledger import Evidence, Run
    from .evidence_sources import reauthorize

    run = db.scalar(
        select(Run)
        .filter_by(project_id=pid, run_id=run_id, version=payload.version)
        .with_for_update()
    )
    if not run or run.frozen.get("project_id") != pid:
        raise changed
    reauthorize(db, settings=settings, user_id=actor.user.user_id, frozen=run.frozen)
    for row in db.scalars(select(Evidence).filter_by(run_id=run_id)):
        if row.anchor.get("project_id") != pid:
            raise changed
        for link in row.rules:
            if link["fingerprint"] != payload.fingerprint:
                continue
            if payload.cause_code == "business_conflict":
                targets = {a["ref"] for a in link.get("alternatives", [])} | {
                    link.get("target_ref")
                }
                if link["status"] != "CONFLICTED" or payload.ref not in targets:
                    raise changed
            elif not row.required:
                raise changed
            return f"{run_id} · {payload.fingerprint}"
    raise changed


def decide_impact(engine, pid, proposal_id, actor, payload, request_id, *, settings=None):
    from datetime import datetime

    changed = AppError(
        status_code=409, code="IMPACT_BASE_CHANGED", message="请核对当前发布、受影响指标和审校依据"
    )
    require_permission(actor, "distill:manage", project_id=pid)
    with create_session_factory(engine).begin() as db:
        lock_project(db, pid)
        actor = resolve_job_actor(db, user_id=actor.user.user_id, job_id=request_id)
        for permission in ("knowledge:assets", "distill:manage"):
            require_permission(actor, permission, project_id=pid)
        project = db.get(Project, pid)
        current = db.get(CurrentRelease, pid)
        if (
            not current
            or current.release_id != payload.release_id
            or project.status != "active"
            or project.project_type != "warehouse"
        ):
            raise changed
        view = baseline(db, pid, current.release_id)
        build = db.scalar(select(Build).filter_by(project_id=pid, release_id=current.release_id))
        if payload.ref not in view["evidence"]:
            raise changed
        if isinstance(payload, CoverageImpact):
            trigger = coverage_trigger(db, settings, actor, pid, proposal_id, payload, changed)
        else:
            proposal, rev = reviewed_revision(db, pid, proposal_id, payload, changed)
            trigger = f"{proposal_id} · r{rev.revision} · {rev.evidence_sha256}"
        now = _utc_now()
        items = entries(db, view)
        if isinstance(payload, ImpactDecision) and payload.recovery_for:
            from ..semantics.models import ZoneCFile

            file_commit = db.scalar(
                select(ZoneCFile.commit_sha).where(
                    ZoneCFile.project_id == pid,
                    ZoneCFile.file_path == view["evidence"][payload.ref]["file_path"],
                )
            )
            key = payload.recovery_for
            item = items.get(key)
            if (
                not item
                or not item.get("confirmed_at")
                or item["ref"] != payload.ref
                or item["cause_code"] != payload.cause_code
                or key in view.get("recovery_proofs", {})
                or proposal.approved_revision != rev.revision
                or proposal.committed_revision != rev.revision
                or not proposal.committed_sha
                or proposal.committed_sha not in (project.git_head, file_commit)
                or not proposal.approved_at
                or _as_utc(proposal.approved_at) <= datetime.fromisoformat(item["confirmed_at"])
            ):
                raise changed
            item["review"] = dict(
                commit=proposal.committed_sha, proposal=proposal_id, revision=rev.revision
            )
        else:
            item = cause(view, payload.ref, payload.cause_code, trigger)
            key = item["id"]
            item.update(confirmed_at=now.isoformat(), execution=execution_digest(view, payload.ref))
            items.setdefault(key, item)
        save(db, build, items)
        _record_audit(
            db,
            action="metric_recovery_review"
            if isinstance(payload, ImpactDecision) and payload.recovery_for
            else "metric_disable",
            outcome="success",
            reason_code=key,
            request_id=request_id,
            actor_user_id=actor.user.user_id,
            actor_username=actor.user.username,
            now=now,
            project_id=pid,
            release_id=current.release_id,
        )
        return key


def reviewed_revision(db, pid, proposal_id, payload, changed):
    proposal = db.scalar(
        select(DistillationProposal)
        .filter_by(project_id=pid, proposal_id=proposal_id, current_revision=payload.revision)
        .with_for_update()
    )
    rev = db.scalar(
        select(DistillationRevision).filter_by(
            project_id=pid,
            proposal_id=proposal_id,
            revision=payload.revision,
            evidence_sha256=payload.evidence_sha256,
        )
    )
    if not proposal or not rev:
        raise changed
    verify_review_evidence(rev)
    return proposal, rev
