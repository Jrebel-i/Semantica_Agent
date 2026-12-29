"""Release verification, project metrics and controlled static alignment."""

import json
import logging
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal
from uuid import uuid4
from zoneinfo import ZoneInfo

from pydantic import AfterValidator, BaseModel, ConfigDict, Field
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import SQLAlchemyError

from semantica_agent.core.envelope import as_utc
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.builds.events import covered
from semantica_agent.modules.builds.models import Build, CurrentRelease
from semantica_agent.modules.builds.policy import iter_published_summaries
from semantica_agent.modules.chat.models import ChatEvent, ChatRun
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.usecases import _utc_now, lock_membership_writes, resolve_job_actor
from semantica_agent.modules.jobs.models import BackgroundJob as Job
from semantica_agent.modules.jobs.usecases import (
    JobExecutionOutcome,
    SubmitJobInput,
    complete_in_session,
    live_attempt,
    lock_job,
    submit_job_in_session,
)
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.projects.pg_scope import (
    _runtime_evolution_binding,
    alignment_batch_key,
    alignment_import_scope,
    authorize_alignment_job_scope,
    authorize_evolution_scope,
)
from semantica_agent.modules.query.execution import Execution
from semantica_agent.modules.query.plans import QueryPlan
from semantica_agent.modules.query.targets import turn_scope
from semantica_agent.modules.warehouse.publication import delivered_snapshot, lock_project

from .. import alignment
from ..evolution_models import EvolutionCase as Case
from ..evolution_models import EvolutionGovernanceAudit as Audit
from ..evolution_models import EvolutionVerificationRun as Run
from ..evolution_models import ProjectDailyBudget
from ..evolution_models import ProjectEvolutionPolicy as Policy
from ..evolution_policy import _daily_limit
from ..feedback import Feedback, Mention
from ..models import DistillationProposal as Proposal
from ..models import DistillationRevision as Revision

UtcTimestamp = Annotated[datetime, AfterValidator(as_utc)]
logger = logging.getLogger(__name__)
_KIND = "evolution.auto_alignment"


class Trigger(BaseModel):
    model_config = ConfigDict(extra="forbid")
    b_version: str | None = Field(default=None, min_length=1, max_length=64)


class AlignmentJob(BaseModel):
    job_id: str
    state: str
    b_version: str
    error_code: str | None = None
    processed: int = 0
    remaining: int = 0
    failed: int = 0
    partial: bool = False


def _summary(row):
    result = json.loads(row.result_json or "{}") if isinstance(row, Job) else {}
    return AlignmentJob(
        job_id=row.job_id,
        state=row.state,
        b_version=row.input_version,
        error_code=row.error_code,
        **{k: result[k] for k in ("processed", "remaining", "failed", "partial") if k in result},
    )


def latest_job(db, pid):
    row = db.scalar(
        select(Job)
        .filter_by(project_id=pid, kind=_KIND)
        .order_by(Job.created_at.desc(), Job.job_id.desc())
        .limit(1)
    )
    return _summary(row) if row else None


def _policy(db, project, *, lock, job=None):
    pid = project.project_id
    policy = db.get(Policy, pid, with_for_update=lock, populate_existing=True)
    if (
        project.status != "active"
        or project.project_type != "warehouse"
        or not policy
        or not policy.auto_alignment_enabled
        or not policy.auto_alignment_actor_user_id
    ):
        raise AppError.conflict("AUTO_ALIGNMENT_POLICY_BLOCKED", "当前项目策略不允许自动对齐")
    if job and job.user_id != policy.auto_alignment_actor_user_id:
        raise AppError.forbidden("AUTO_ALIGNMENT_ACTOR_REVOKED", "自动对齐执行人已变更")
    actor = check_actor(
        db,
        pid,
        policy.auto_alignment_actor_user_id,
        assets=True,
        job_id=job.job_id if job else _KIND,
    )
    return policy, actor


def alignment_ready(db, row):
    try:
        authorize_evolution_scope(db, project_id=row.project_id, actor_user_id=row.user_id)
    except AppError as exc:
        # Let the leased worker record revocation or archival as a terminal denial.
        return exc.status_code in (401, 403) or exc.code == "PROJECT_NOT_READY"
    policy = db.get(Policy, row.project_id)
    return not policy or _daily_scans(db, policy) < policy.auto_alignment_daily_cap


def _daily_scans(db, policy):
    pid = policy.project_id
    zone = ZoneInfo(policy.budget_timezone)
    start = datetime.now(zone).replace(hour=0, minute=0, second=0, microsecond=0).astimezone(UTC)
    return db.scalar(
        select(func.count())
        .select_from(Audit)
        .where(
            Audit.project_id == pid,
            Audit.action == "alignment.completed",
            Audit.created_at >= start,
        )
    )


def _check_cap(db, policy, *, enqueue=False, current_b_version=None):
    used = _daily_scans(db, policy)
    if enqueue:
        # Project is locked here; any running job for an older B version will
        # fail stale before completion and must not consume today's cap slot.
        used += db.scalar(
            select(func.count())
            .select_from(Job)
            .where(
                Job.project_id == policy.project_id,
                Job.kind == _KIND,
                Job.input_version == current_b_version,
                Job.state.in_(("pending_dispatch", "queued", "running")),
            )
        )
    if used >= policy.auto_alignment_daily_cap:
        raise AppError.conflict("AUTO_ALIGNMENT_DAILY_CAP", "今日自动对齐次数已达上限")


def enqueue_auto_alignment(db, *, project_id, actor_user_id, b_version=None):
    """Stage the outbox entry and its authorization receipt in one transaction."""
    pid = project_id
    lock_membership_writes(db)
    lock_project(db, pid)
    check_actor(db, pid, actor_user_id, assets=True)
    authorize_evolution_scope(db, project_id=pid, actor_user_id=actor_user_id, action="write")
    policy, _ = _policy(db, db.get(Project, pid), lock=True)
    _, batch = alignment._delivery(db, pid)
    if b_version and b_version != batch.batch_id:
        raise alignment.stale()
    return _enqueue(db, policy, actor_user_id, batch.batch_id, manual=True)


def reconcile_due_alignments(engine):
    """Use the dispatch tick to catch missed deliveries, changed inputs and deferred budgets."""
    from semantica_agent.modules.warehouse.delivery import delivered_query
    from semantica_agent.modules.warehouse.models import DtbPullBatch

    sessions = create_session_factory(engine)
    with sessions() as db:
        projects = db.scalars(
            select(Project.project_id).where(
                Project.project_type == "warehouse",
                Project.status == "active",
                delivered_query(Project.project_id, DtbPullBatch.batch_id).exists(),
            )
        ).all()
    for pid in projects:
        try:
            with sessions.begin() as db:
                lock_project(db, pid)
                batch = delivered_snapshot(db, pid, summary=True)
                if not batch:
                    continue
                # Dispatch handles active leases. Failed jobs require explicit recovery.
                last = db.scalar(
                    select(Job)
                    .filter_by(project_id=pid, kind=_KIND, input_version=batch.batch_id)
                    .order_by(Job.created_at.desc(), Job.job_id.desc())
                    .limit(1)
                )
                if last and (
                    last.state != "succeeded"
                    or json.loads(last.result_json or "{}").get("failed_recovery_required")
                ):
                    continue
                enqueue_import_alignment(db, batch)
        except AppError as exc:
            logger.info("Periodic alignment skipped project=%s code=%s", pid, exc.code)
        except (SQLAlchemyError, ValueError, TypeError, KeyError, OSError) as exc:
            logger.warning("Periodic alignment failed project=%s code=%s", pid, type(exc).__name__)


def refresh_project_alignment(db, project_id):
    """Call under the project lock, without entering the manual IAM write path."""
    db.flush()
    try:
        with db.begin_nested():
            enqueue_project_alignment(db, project_id)
    except Exception as exc:
        logger.info(
            "Alignment skipped project=%s code=%s",
            project_id,
            exc.code if isinstance(exc, AppError) else type(exc).__name__,
        )


def enqueue_project_alignment(db, project_id):
    project = db.get(Project, project_id)
    if project is None or project.project_type != "warehouse":
        return
    batch = delivered_snapshot(db, project_id, summary=True)
    if batch is not None:
        return enqueue_import_alignment(db, batch)


@contextmanager
def _delivered_alignment_scope(db, batch):
    # Publication can already have consumed or paused the original B outbox event.
    if not batch.build_job_id:
        raise alignment.stale()
    event = db.get(Job, batch.build_job_id)
    if not event:
        raise alignment.stale()
    if event.state == "pending_dispatch":
        with alignment_import_scope(db, batch) as project:
            yield project
        return
    pid = batch.project_id
    current = delivered_snapshot(db, pid, summary=True)
    if (
        not current
        or current.batch_id != batch.batch_id
        or current.build_job_id != event.job_id
        or event.project_id != pid
        or event.kind != "s07_build"
        or event.state not in {"queued", "running", "succeeded", "needs_reconcile", "failed"}
        or json.loads(event.payload_json)
        != dict(
            project_id=pid,
            batch_id=current.batch_id,
            scope_hash=current.scope_hash,
            manifest_sha256=current.manifest_sha256,
        )
    ):
        raise alignment.stale()
    pg = db.get_bind().dialect.name == "postgresql"
    if pg:
        previous = db.scalar(text("SELECT current_setting('semantica.evolution_scope', true)"))
    yield _runtime_evolution_binding(db, pid)
    db.flush()
    if pg:
        db.execute(
            text("SELECT set_config('semantica.evolution_scope',:prior,true)"),
            {"prior": previous or ""},
        )


def enqueue_import_alignment(db, batch):
    with _delivered_alignment_scope(db, batch) as project:
        policy, actor = _policy(db, project, lock=True)
        _, delivered = alignment._delivery(db, project.project_id)
        if delivered.batch_id != batch.batch_id:
            raise alignment.stale()
        return _enqueue(db, policy, actor.user.user_id, delivered.batch_id)


def _required_sides(db, pid):
    return ("c_head", "c_live") if alignment._release(db, pid) else ("c_head",)


def _current(db, project, scan, version, uid):
    if not scan or scan.b_version != version:
        return False
    try:
        alignment._check_inputs(db, project, scan.inputs, uid)
    except AppError as exc:
        if exc.code != "ALIGNMENT_STALE":
            raise
        return False
    return True


def _enqueue(db, policy, actor_user_id, version, *, manual=False):
    pid = policy.project_id
    # Project is locked. A concurrent claim that already won keeps its running lease.
    db.execute(
        update(Job)
        .where(
            Job.project_id == pid,
            Job.kind == _KIND,
            Job.input_version != version,
            Job.state.in_(("pending_dispatch", "queued")),
        )
        .values(state="failed", error_code="AUTO_ALIGNMENT_SUPERSEDED", updated_at=_utc_now())
    )
    existing = db.scalar(
        select(Job)
        .filter_by(project_id=pid, kind=_KIND, input_version=version)
        .order_by(Job.created_at.desc(), Job.job_id.desc())
        .limit(1)
    )
    number = 1
    if existing:
        number = json.loads(existing.payload_json).get("batch", 1)
        if existing.state == "succeeded":
            receipt = json.loads(existing.result_json or "{}")
            project = db.get(Project, pid)
            scans = [db.get(alignment.Scan, (pid, side)) for side in _required_sides(db, pid)]
            if not receipt.get("partial") and all(
                scan
                and scan.coverage_complete
                and _current(db, project, scan, version, policy.auto_alignment_actor_user_id)
                for scan in scans
            ):
                return _summary(existing)
            number += 1
        elif existing.state != "failed":
            if existing.state == "running":
                audit(
                    db,
                    pid,
                    actor_user_id,
                    "alignment.rescan_requested",
                    existing.job_id,
                    {"b_version": version},
                )
            return _summary(existing)
    _check_cap(db, policy, enqueue=True, current_b_version=version)
    return _stage_batch(db, policy, actor_user_id, version, number, recover_failed=manual)


def _stage_batch(db, policy, actor_user_id, version, number, *, recover_failed=False):
    pid = policy.project_id
    key = alignment_batch_key(version, number)
    payload = {"b_version": version}
    if number > 1:
        payload["batch"] = number
    job = submit_job_in_session(
        db,
        SubmitJobInput(
            project_id=pid,
            kind=_KIND,
            dedupe_key=key,
            input_version=version,
            payload=payload,
        ),
        user_id=policy.auto_alignment_actor_user_id,
    )
    audit(
        db,
        pid,
        actor_user_id,
        "alignment.enqueued",
        job.job_id,
        {
            "b_version": version,
            "executor": job.user_id,
            "batch": number,
            "recover_failed": recover_failed,
        },
    )
    return _summary(job)


def _discover(db, settings, job):
    # No business locks during snapshot compilation and candidate enumeration.
    pid = job.project_id
    project = authorize_alignment_job_scope(db, job)
    policy, actor = _policy(db, project, lock=False, job=job)
    _check_cap(db, policy)
    sides = _required_sides(db, pid)
    batch = job.payload.get("batch", 1)
    admission = db.scalar(
        select(Audit.details_json).filter_by(
            project_id=pid, action="alignment.enqueued", target_key=job.job_id
        )
    )
    retry = json.loads(admission or "{}").get("recover_failed", False)
    snapshots = []
    for side in sides:
        last = db.get(alignment.Scan, (pid, side))
        if (
            batch > 1
            and last
            and (last.coverage_complete or (last.status == "failed" and not retry))
            and _current(db, project, last, job.input_version, actor.user.user_id)
        ):
            continue
        snapshots.append(
            alignment.discover(db, settings, project, actor.user.user_id, side, job.input_version)
        )
    return snapshots


def _finish_scan(db, job, *snapshots):
    pid = job.project_id
    lock_membership_writes(db)
    lock_project(db, pid)
    project = authorize_alignment_job_scope(db, job)
    policy, actor = _policy(db, project, lock=True, job=job)
    _check_cap(db, policy)
    batch = job.payload.get("batch", 1)
    limit = alignment.AlignmentScan().limit
    report = alignment.AlignmentReport(b_version=job.input_version)
    for snapshot in snapshots:
        page = alignment.reconcile(db, project, actor, job.job_id, snapshot, limit)
        report.processed += page.processed
        report.remaining += page.remaining
        report.failed += page.failed
    sides = _required_sides(db, pid)
    current = []
    for side in sides:
        scan = db.get(alignment.Scan, (pid, side))
        if not scan or scan.b_version != job.input_version:
            raise alignment.stale()
        alignment._check_inputs(db, project, scan.inputs, actor.user.user_id)
        current.append(scan)
    failed_count = sum(s.receipt.get("failed_count", 0) for s in current)
    report.failed_count = failed_count
    report.coverage_complete = all(s.coverage_complete for s in current)
    report.generation = current[0].generation
    # Lock Job only after the candidate writes. A stale attempt rolls back every effect.
    _, now = lock_job(db, job.job_id)
    result = report.model_dump(exclude={"items"})
    result.update(
        partial=bool(failed_count or report.remaining),
        batch=batch,
        failed_count=failed_count,
        remaining_untried=report.remaining,
        failed_recovery_required=bool(failed_count and not report.remaining),
    )
    if job.heartbeat_failed.is_set() or not complete_in_session(
        db, job.job_id, job.lease_token, job.attempt, result, now, result
    ):
        raise AppError.conflict("AUTO_ALIGNMENT_LEASE_LOST", "自动对齐任务已过期")
    audit(db, pid, job.user_id, "alignment.completed", job.job_id, result)
    rescan = (
        db.scalar(
            select(Audit.audit_id)
            .filter_by(project_id=pid, action="alignment.rescan_requested", target_key=job.job_id)
            .limit(1)
        )
        is not None
    )
    if report.remaining or rescan:
        db.flush()
        # Persist the continuation even when today's last slot was just consumed.
        _stage_batch(db, policy, job.user_id, job.input_version, batch + 1)
    return JobExecutionOutcome(status="succeeded", result=result)


def execute_alignment(engine, settings, job):
    factory = create_session_factory(engine)
    try:
        with factory() as db:
            snapshot = _discover(db, settings, job)
        with factory.begin() as db:
            return _finish_scan(db, job, *snapshot)
    except AppError as exc:
        code = exc.code
    except (KeyError, ValueError, TypeError, OSError, SQLAlchemyError):
        code = "AUTO_ALIGNMENT_SCAN_FAILED"
    # A denial is an attempt receipt, independent of the later Job failure CAS.
    # Recovery can start a new attempt after a crash between the two transactions.
    if code != "AUTO_ALIGNMENT_LEASE_LOST":
        with factory.begin() as db:
            lock_project(db, job.project_id)
            _, now = lock_job(db, job.job_id)
            if db.scalar(
                select(Job.job_id).where(
                    live_attempt(job.job_id, job.lease_token, job.attempt, now)
                )
            ):
                authorize_alignment_job_scope(db, job)
                audit(
                    db,
                    job.project_id,
                    job.user_id,
                    "alignment.failed",
                    job.job_id,
                    {"error_code": code, "attempt": job.attempt},
                )
                if (
                    code == "ALIGNMENT_STALE"
                    and db.scalar(
                        select(Audit.audit_id)
                        .filter_by(
                            project_id=job.project_id,
                            action="alignment.rescan_requested",
                            target_key=job.job_id,
                        )
                        .limit(1)
                    )
                    is not None
                ):
                    try:
                        with db.begin_nested():
                            project = authorize_alignment_job_scope(db, job)
                            policy, _ = _policy(db, project, lock=True, job=job)
                            _, delivered = alignment._delivery(db, job.project_id)
                            if delivered.batch_id == job.input_version:
                                _stage_batch(
                                    db,
                                    policy,
                                    job.user_id,
                                    job.input_version,
                                    job.payload.get("batch", 1) + 1,
                                )
                    except (AppError, SQLAlchemyError, ValueError, KeyError):
                        pass
    return JobExecutionOutcome(
        status="failed", error_code=code, error_message="自动对齐未执行，请检查项目授权、策略与快照"
    )


def audit(db, pid, uid, action, target, details):
    db.add(
        Audit(
            audit_id=uuid4().hex,
            project_id=pid,
            actor_user_id=uid,
            action=action,
            target_key=target,
            details_json=json.dumps(details, ensure_ascii=False),
        )
    )


def check_actor(db, pid, uid, *, assets=False, job_id="governance"):
    try:
        actor = resolve_job_actor(db, user_id=uid, job_id=job_id, project_id=pid)
        require_permission(actor, "distill:manage", project_id=pid)
        if assets:
            require_permission(actor, "knowledge:assets", project_id=pid)
        return actor
    except AppError as exc:
        raise AppError.forbidden(
            "AUTO_ALIGNMENT_ACTOR_REVOKED" if assets else "DOMAIN_OWNER_INVALID",
            "指定用户没有所需项目权限",
        ) from exc


class VerifyInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    outcome: Literal["VERIFIED_RESOLVED", "REGRESSED"]
    release_id: str = Field(min_length=1, max_length=32)
    basis: str = Field(min_length=1, max_length=4000)


class Verification(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    verification_id: str
    case_id: str
    release_id: str
    proposal_id: str | None
    status: Literal["PUBLISHED_UNVERIFIED", "VERIFIED_RESOLVED", "REGRESSED"]
    verified_by_user_id: str | None
    basis: str | None
    recurrence_count: int
    created_at: UtcTimestamp
    verified_at: UtcTimestamp | None


class History(BaseModel):
    items: list[Verification]


def _case(db, pid, case_id, *, lock=False):
    stmt = select(Case).filter_by(project_id=pid, case_id=case_id)
    if lock:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    row = db.scalar(stmt)
    if not row:
        raise AppError.not_found("CASE_NOT_FOUND", "事项不存在")
    return row


def history(db, pid, case_id):
    _case(db, pid, case_id)
    rows = db.scalars(
        select(Run)
        .filter_by(project_id=pid, case_id=case_id)
        .order_by(Run.created_at.desc(), Run.verification_id.desc())
    )
    return History(items=list(rows))


def current_effective_proposals(db, pid, proposal_ids=None) -> set[str]:
    """Combine inherited revision ownership with events covered by the live release."""
    current = db.get(CurrentRelease, pid)
    if not current:
        return set()
    return effective_proposals_in_release(db, pid, current.release_id, proposal_ids)


def effective_proposals_in_release(db, pid, release_id, proposal_ids=None) -> set[str]:
    """File ownership can survive another commit. Evidence needs complete event coverage."""
    if not release_id:
        return set()
    query = select(Proposal.proposal_id, Proposal.committed_revision, Proposal.commit_status).where(
        Proposal.project_id == pid,
        Proposal.status == "approved",
        Proposal.commit_status.in_(("committed", "evidence_only")),
    )
    if proposal_ids is not None:
        query = query.where(Proposal.proposal_id.in_(proposal_ids))
    rows = db.execute(query).all()
    files = {key: revision for key, revision, status in rows if status == "committed"}
    effective = inherited_file_proposals(db, pid, files, release_id=release_id)
    remaining = {key for key, _, _ in rows} - effective
    if remaining:
        effective.update(_published(db, pid, release_id=release_id, proposal_ids=remaining))
    return effective


def inherited_file_proposals(db, pid, files, *, release_id=None):
    """Match committed file owners in one release, or across history for alignment recurrence."""
    if not files:
        return set()
    effective = set()
    for build, summary in iter_published_summaries(db, pid, release_id=release_id):
        view = summary.delivery
        if view.get("project_id") != pid or view.get("c_commit") != build.c_commit:
            continue
        effective.update(
            key for key, revision in summary.approval_keys or () if files.get(key) == revision
        )
        if len(effective) == len(files):
            break
    return effective


def _published(db, pid, *, since=None, release_id=None, proposal_id=None, proposal_ids=None):
    """Match immutable approvals to frozen S07 inputs, including coalesced events."""
    approvals = (
        select(
            Proposal.proposal_id,
            Proposal.commit_status,
            Proposal.committed_sha,
            Proposal.committed_revision,
            Revision.revision,
            Revision.base_c_commit,
            Revision.manifest_sha256,
            Revision.evidence_sha256,
            Job.payload_json,
        )
        .join(
            Revision,
            (Revision.project_id == pid)
            & (Revision.proposal_id == Proposal.proposal_id)
            & (Revision.revision == Proposal.approved_revision),
        )
        .join(
            Job,
            (Job.project_id == pid)
            & (Job.job_id == Proposal.build_job_id)
            & (Job.kind == "s07_build"),
        )
        .where(
            Proposal.project_id == pid,
            Proposal.status == "approved",
            Proposal.commit_status.in_(("committed", "evidence_only")),
        )
    )
    if proposal_id is not None:
        approvals = approvals.where(Proposal.proposal_id == proposal_id)
    if proposal_ids is not None:
        approvals = approvals.where(Proposal.proposal_id.in_(proposal_ids))
    events = {}
    for row in db.execute(approvals):
        try:
            event = json.loads(row.payload_json)
            if event.get("project_id") != pid:
                continue
            review = next(
                (
                    r
                    for r in event.get("commit_reviews", [event])
                    if r.get("proposal_id") == row.proposal_id
                ),
                None,
            )
            if not review or any(
                review.get(k) != getattr(row, k)
                for k in ("revision", "manifest_sha256", "evidence_sha256")
            ):
                continue
            if row.commit_status == "evidence_only":
                if (
                    "base_commit_sha" not in event
                    or event["base_commit_sha"] != row.base_c_commit
                    or "commit_sha" in event
                    or "commit_reviews" in event
                ):
                    continue
            elif (
                not row.committed_sha
                or row.committed_revision != row.revision
                or event.get("commit_sha") != row.committed_sha
                or "base_commit_sha" in event
            ):
                continue
            if "batch_id" not in event:
                events[row.proposal_id] = event
        except (AttributeError, TypeError, ValueError):
            continue
    if not events:
        return set()
    c_commits = (
        {event["commit_sha"] for event in events.values()}
        if release_id is None and all("commit_sha" in event for event in events.values())
        else None
    )
    delivered = set()
    # Consume each proposal at its first delivery, before applying the reporting window.
    for build, summary in iter_published_summaries(
        db, pid, release_id=release_id, c_commits=c_commits, order_by_job_updated=True
    ):
        try:
            view = summary.delivery
            if view.get("project_id") != pid or view.get("c_commit") != build.c_commit:
                continue
            ids = set(view.get("evidence_coverage", {}))
            ids.update(r["proposal_id"] for r in view.get("commit_reviews", []))
            if view.get("commit_review"):
                ids.add(view["commit_review"]["proposal_id"])
            for key in ids.intersection(events):
                if covered(events[key], view):
                    del events[key]
                    if since is None or as_utc(build.updated_at) >= since:
                        delivered.add(key)
        except (AppError, AttributeError, KeyError, TypeError, ValueError):
            continue
        if not events:
            break
    return delivered


def verify(db, pid, case_id, uid, payload):
    case = _case(db, pid, case_id, lock=True)
    if not db.scalar(
        select(Build.job_id).filter_by(
            project_id=pid, release_id=payload.release_id, stage="published"
        )
    ):
        raise AppError.invalid("RELEASE_NOT_PUBLISHED", "请选择本项目已发布的版本")
    proposal_id = case.active_proposal_id
    if (
        case.conflict_flag
        or case.state not in {"APPROVED", "COMMITTED", "PUBLISHED_UNVERIFIED", "VERIFIED_RESOLVED"}
        or not proposal_id
        or proposal_id
        not in effective_proposals_in_release(db, pid, payload.release_id, [proposal_id])
    ):
        raise AppError.conflict("CASE_NOT_PUBLISHED", "该发布未交付当前事项修订或事项已重开")
    if db.scalar(
        select(Run.verification_id)
        .filter_by(
            project_id=pid, case_id=case_id, release_id=payload.release_id, proposal_id=proposal_id
        )
        .where(Run.status.in_((payload.outcome, "REGRESSED")))
        .limit(1)
    ):
        raise AppError.conflict("VERIFICATION_DUPLICATE", "此版本已有相同复验结论")
    regressed = payload.outcome == "REGRESSED"
    if regressed:
        sibling = db.scalar(
            select(Case.case_id).where(
                Case.project_id == pid,
                Case.subject_key == case.subject_key,
                Case.case_id != case_id,
                Case.state.not_in(("CLOSED", "VERIFIED_RESOLVED")),
            )
        )
        if sibling:
            raise AppError.conflict("CASE_ALREADY_ACTIVE", "同一主题已有待处理事项")
        case.priority = min(case.priority, "P1")
        case.active_proposal_id = None
    ts = _utc_now()
    case.state = "NEEDS_REVIEW" if regressed else "VERIFIED_RESOLVED"
    case.updated_at = ts
    case.generation += 1
    count = db.scalar(
        select(func.count())
        .select_from(Run)
        .filter_by(project_id=pid, case_id=case_id, status="REGRESSED")
    )
    result = Run(
        verification_id=uuid4().hex,
        project_id=pid,
        case_id=case_id,
        release_id=payload.release_id,
        proposal_id=proposal_id,
        status=payload.outcome,
        verified_by_user_id=uid,
        basis=payload.basis,
        recurrence_count=count + int(regressed),
        created_at=ts,
        verified_at=ts,
    )
    db.add(result)
    audit(
        db,
        pid,
        uid,
        "case.verify",
        case_id,
        {
            "verification_id": result.verification_id,
            "outcome": result.status,
            "release_id": result.release_id,
        },
    )
    return Verification.model_validate(result)


class DailyBudget(BaseModel):
    limit: int
    used: int
    inflight: int
    remaining: int


class Funnel(BaseModel):
    days: int
    total_turns: int
    retrieval_hit: int
    clarification_triggered: int
    sql_validated: int
    sql_executed: int
    corrections_submitted: int
    cases_clustered: int
    proposals_drafted: int
    proposals_published: int
    verified_resolved: int
    published_unverified_count: int
    regressed_count: int
    recurrence_rate: float
    daily_budget: DailyBudget


def funnel(db, pid, days):
    since = _utc_now() - timedelta(days=days)

    def event(name, *criteria):
        return (
            select(ChatEvent.seq)
            .where(ChatEvent.run_id == ChatRun.run_id, ChatEvent.event == name, *criteria)
            .exists()
        )

    executed = (
        select(Execution.query_exec_id)
        .join(QueryPlan, QueryPlan.slot == Execution.slot)
        .where(
            *turn_scope(QueryPlan),
            Execution.project_id == pid,
            Execution.user_id == ChatRun.user_id,
            Execution.status == "completed",
        )
        .exists()
    )
    count = func.count()
    turns = db.execute(
        select(
            count.label("total_turns"),
            count.filter(
                event("tool.result", ChatEvent.payload["citations"][0].as_string().is_not(None))
            ).label("retrieval_hit"),
            count.filter(event("hitl.clarification")).label("clarification_triggered"),
            count.filter(event("sql.validated")).label("sql_validated"),
            count.filter(executed).label("sql_executed"),
        )
        .select_from(ChatRun)
        .where(
            ChatRun.project_id == pid,
            ChatRun.created_at >= since,
            ChatRun.is_evaluation.is_(False),
            ChatRun.status == "completed",
        )
    ).one()
    corrections = db.scalar(
        select(count)
        .select_from(Mention)
        .join(Feedback, Mention.item_id == Feedback.item_id)
        .where(
            Feedback.project_id == pid,
            Feedback.channel == "correction",
            Mention.created_at >= since,
        )
    )
    published = _published(db, pid, since=since)
    drafted = db.scalar(
        select(count)
        .select_from(Proposal)
        .where(Proposal.project_id == pid, Proposal.created_at >= since)
    )
    released = len(published)
    pending = (
        ~Case.conflict_flag
        & Case.state.in_(("APPROVED", "COMMITTED", "PUBLISHED_UNVERIFIED"))
        & Case.active_proposal_id.in_(published)
    )
    cases, waiting = db.execute(
        select(count.filter(Case.created_at >= since), count.filter(pending))
        .select_from(Case)
        .where(Case.project_id == pid)
    ).one()
    # Count verification outcomes in this window. A regression is final for its
    # (case, release, proposal), even after another version has been verified.
    resolved, regressed = db.execute(
        select(
            count.filter(Run.status == "VERIFIED_RESOLVED"), count.filter(Run.status == "REGRESSED")
        ).where(Run.project_id == pid, Run.created_at >= since)
    ).one()
    limit, day = _daily_limit(db, pid, lock_policy=False)
    ledger = db.get(ProjectDailyBudget, (pid, day))
    used = ledger.settled_calls if ledger else 0
    inflight = ledger.reserved_calls + ledger.unknown_calls if ledger else 0
    return Funnel(
        **turns._mapping,
        days=days,
        corrections_submitted=corrections,
        cases_clustered=cases,
        proposals_drafted=drafted,
        proposals_published=released,
        verified_resolved=resolved,
        published_unverified_count=waiting,
        regressed_count=regressed,
        recurrence_rate=regressed / (regressed + resolved) if regressed + resolved else 0.0,
        daily_budget=DailyBudget(
            limit=limit, used=used, inflight=inflight, remaining=max(0, limit - used - inflight)
        ),
    )
