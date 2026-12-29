"""Consume S05, S06 and S11 outbox rows only when covered by verified inputs."""

import json
import re

from sqlalchemy import Engine, func, select, text, tuple_
from sqlalchemy.orm import Session

from semantica_agent.config import Settings
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.distillation.approved_evidence import approvals
from semantica_agent.modules.distillation.approved_evidence import digest as review_digest
from semantica_agent.modules.distillation.evolution_models import ZoneCCommitGroup as Group
from semantica_agent.modules.distillation.evolution_models import ZoneCCommitGroupMember as Member
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.usecases import _utc_now, resolve_job_actor
from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.projects.pg_scope import (
    authorize_evolution_scope,
    evolution_read_scope,
)
from semantica_agent.modules.semantics.models import ZoneCCommitRun
from semantica_agent.modules.warehouse.delivery import latest_delivered_batch
from semantica_agent.modules.warehouse.models import DtbPullBatch, DtbPullConfig
from semantica_agent.modules.warehouse.publication import VERSION as B_EVENT_VERSION
from semantica_agent.modules.warehouse.publication import lock_project

from .models import Build, CurrentRelease
from .schemas import BuildInput


def _has_revision(record):
    # Python would otherwise match true and 1.0 with revision 1.
    return (
        isinstance(record, dict) and type(record.get("revision")) is int and record["revision"] > 0
    )


def _version(data):
    v = data.get("event_version", 1)
    return v if type(v) is int and v in (1, 2) else None


def valid_reviews(rows):
    if not isinstance(rows, list) or not rows:
        return False
    paths = set()
    previous = ""
    for r in rows:
        if not _has_revision(r) or set(r) != {
            "proposal_id",
            "revision",
            "manifest_sha256",
            "evidence_sha256",
            "approved_by_user_id",
            "file_paths",
            "deleted_paths",
        }:
            return False
        if (
            not all(
                isinstance(r[k], str) and r[k]
                for k in (
                    "proposal_id",
                    "approved_by_user_id",
                    "manifest_sha256",
                    "evidence_sha256",
                )
            )
            or r["proposal_id"] <= previous
        ):
            return False
        previous = r["proposal_id"]
        if not all(
            re.fullmatch("[0-9a-f]{64}", r[k]) for k in ("manifest_sha256", "evidence_sha256")
        ):
            return False
        for files in (r["file_paths"], r["deleted_paths"]):
            if (
                not isinstance(files, list)
                or not all(isinstance(p, str) and p for p in files)
                or sorted(set(files)) != files
            ):
                return False
        if (
            not r["file_paths"]
            or paths.intersection(r["file_paths"])
            or not set(r["deleted_paths"]) <= set(r["file_paths"])
        ):
            return False
        paths.update(r["file_paths"])
    return True


def _group_owned(db, row, data, *, actor_user_id=None, permission="distill:manage"):
    pid = row.project_id
    reviews = data.get("commit_reviews")
    if (
        not valid_reviews(reviews)
        or data.get("executor_id") != row.user_id
        or not isinstance(data.get("group_id"), str)
        or not isinstance(data.get("commit_sha"), str)
    ):
        return False
    if db.get_bind().dialect.name == "postgresql":
        builder = db.scalar(text("SELECT current_user")) == "semantica_builder"
        if not builder:
            with evolution_read_scope(
                db,
                project_id=pid,
                actor_user_id=actor_user_id or row.user_id,
                permission=permission,
            ):
                return _matches_group(db, row, data)
        if db.info.get("publishing_project") != pid:
            authorize_evolution_scope(
                db, project_id=pid, actor_user_id=actor_user_id or row.user_id, action="build"
            )
    return _matches_group(db, row, data)


def _matches_group(db, row, data):
    pid = row.project_id
    reviews = data["commit_reviews"]
    gid = data["group_id"]
    group = db.execute(
        select(Group.sealed_digest, Group.member_count).filter_by(
            project_id=pid, group_id=gid, state="COMMITTED", committed_sha=data["commit_sha"]
        )
    ).one_or_none()
    if (
        not group
        or group.member_count != len(reviews)
        or group.sealed_digest != review_digest(reviews)
        or group.sealed_digest != data.get("manifest_sha256")
    ):
        return False
    if (
        db.scalar(select(func.count()).select_from(Member).filter_by(project_id=pid, group_id=gid))
        != group.member_count
    ):
        return False
    from semantica_agent.modules.distillation.models import DistillationDecision as D
    from semantica_agent.modules.distillation.models import DistillationProposal as P

    m = Member
    rows = (
        db.execute(
            select(
                m.proposal_id,
                m.revision,
                m.manifest_sha256,
                m.evidence_sha256,
                m.approved_by_user_id,
            )
            .where(
                m.project_id == pid,
                m.group_id == gid,
                m.state == "COMMITTED",
                D.project_id == pid,
                D.decision_id == m.decision_id,
                D.proposal_id == m.proposal_id,
                D.revision == m.revision,
                ZoneCCommitRun.project_id == pid,
                ZoneCCommitRun.proposal_id == m.proposal_id,
                ZoneCCommitRun.revision == m.revision,
                ZoneCCommitRun.committed_by_user_id == row.user_id,
                ZoneCCommitRun.build_job_id == row.job_id,
                ZoneCCommitRun.commit_sha == data["commit_sha"],
                ZoneCCommitRun.status == "group_committed",
                D.action == "approve",
                D.reviewer_user_id == m.approved_by_user_id,
                D.manifest_sha256 == m.manifest_sha256,
                D.evidence_sha256 == m.evidence_sha256,
                P.project_id == pid,
                P.proposal_id == m.proposal_id,
                P.build_job_id == row.job_id,
                P.committed_sha == data["commit_sha"],
                P.committed_revision == m.revision,
                P.commit_status == "committed",
                P.commit_error_code.is_(None),
            )
            .order_by(m.proposal_id, m.revision)
        )
        .mappings()
        .all()
    )
    return len(rows) == len(reviews) and all(
        all(r[k] == v for k, v in stored.items()) for stored, r in zip(rows, reviews, strict=True)
    )


def project_group(db, pid, inputs, *, actor_user_id=None, permission="builds:manage"):
    """Reconstruct the v2 proof from the immutable source event, including manual builds."""
    sha = inputs.get("c_commit")
    if not sha or sha == "empty_tree" or "commit_review" in inputs:
        return
    event = db.scalar(
        select(BackgroundJob).filter_by(
            project_id=pid, kind="s07_build", dedupe_key=f"s07_build:{pid}:{sha}"
        )
    )
    if not event:
        raise AppError.conflict("BUILD_INPUT_INVALID", "缺少组提交来源")
    data = json.loads(event.payload_json)
    if (
        not isinstance(data, dict)
        or data.get("project_id") != pid
        or _version(data) != 2
        or not _group_owned(db, event, data, actor_user_id=actor_user_id, permission=permission)
    ):
        raise AppError.conflict("BUILD_INPUT_INVALID", "提交组归属已变化")
    inputs.update(
        commit_reviews=data["commit_reviews"],
        group_id=data["group_id"],
        executor_id=data["executor_id"],
    )
    if not covered(data, inputs):
        raise AppError.conflict("BUILD_INPUT_INVALID", "提交组文件归属不符")


def _owned(session: Session, row: BackgroundJob, approved=None) -> bool:
    try:
        data = json.loads(row.payload_json)
    except ValueError:
        return False
    if not isinstance(data, dict) or data.get("project_id") != row.project_id:
        return False
    if _version(data) == 2:
        return _group_owned(session, row, data)
    if _version(data) != 1 or "commit_reviews" in data:
        return False
    if "base_commit_sha" in data:
        if approved is None:
            approved = approvals(session, row.project_id)
        return any(matches_approval(row, data, a) for a in approved)
    if isinstance(data.get("batch_id"), str):
        if not all(isinstance(data.get(k), str) for k in ("scope_hash", "manifest_sha256")):
            return False
        batch = DtbPullBatch
        return (
            session.scalar(
                select(batch.batch_id).where(
                    batch.batch_id == data["batch_id"],
                    batch.project_id == row.project_id,
                    batch.build_job_id == row.job_id,
                    batch.status == "succeeded",
                    batch.snapshot_status == "imported",
                    batch.scope_hash == data.get("scope_hash"),
                    batch.manifest_sha256 == data.get("manifest_sha256"),
                )
            )
            is not None
        )
    if not isinstance(data.get("commit_sha"), str) or not _has_revision(data):
        return False
    run = session.scalar(
        select(ZoneCCommitRun).where(
            ZoneCCommitRun.build_job_id == row.job_id,
            ZoneCCommitRun.project_id == row.project_id,
            ZoneCCommitRun.status == "committed",
        )
    )
    return bool(
        run
        and run.commit_sha == data["commit_sha"]
        and run.proposal_id == data.get("proposal_id")
        and run.revision == data.get("revision")
        and run.manifest_sha256 == data.get("manifest_sha256")
        and run.evidence_sha256 == data.get("evidence_sha256")
        and run.committed_by_user_id == row.user_id
    )


def matches_approval(row, data, a):
    return (
        row.job_id == a["build_job_id"]
        and row.user_id == a["user_id"]
        and _has_revision(data)
        and _has_revision(a)
        and _version(data) == 1
        and {k: v for k, v in data.items() if k != "event_version"}
        == dict(
            project_id=row.project_id,
            proposal_id=a["proposal_id"],
            revision=a["revision"],
            base_commit_sha=a["base_c_commit"],
            evidence_sha256=a["evidence_sha256"],
            manifest_sha256=a["manifest_sha256"],
        )
    )


def covered(data, inputs):
    if not isinstance(data, dict) or not isinstance(inputs, dict) or not _version(data):
        return False
    if _version(data) == 2:
        reviews = data.get("commit_reviews")
        if (
            set(data)
            != {
                "event_version",
                "commit_reviews",
                "project_id",
                "commit_sha",
                "group_id",
                "executor_id",
                "manifest_sha256",
            }
            or not all(
                isinstance(data[k], str) and data[k]
                for k in ("project_id", "group_id", "executor_id", "commit_sha")
            )
            or "commit_review" in inputs
            or not valid_reviews(reviews)
            or not valid_reviews(inputs.get("commit_reviews"))
            or reviews != inputs["commit_reviews"]
            or review_digest(reviews) != data["manifest_sha256"]
            or data["commit_sha"] != inputs.get("c_commit")
            or any(data[k] != inputs.get(k) for k in ("project_id", "group_id", "executor_id"))
        ):
            return False
        owners = inputs.get("reviews", {})
        if not isinstance(owners, dict) or not all(isinstance(o, dict) for o in owners.values()):
            return False
        expected = set()
        for review in reviews:
            for path in review["file_paths"]:
                if path in review["deleted_paths"]:
                    if path in owners or path in inputs.get("c_file_sha256", {}):
                        return False
                    continue
                expected.add(path)
                owner = owners.get(path)
                if not _has_revision(owner) or any(
                    owner.get(k) != review[k]
                    for k in ("revision", "proposal_id", "manifest_sha256", "evidence_sha256")
                ):
                    return False
        return expected == {p for p, o in owners.items() if o.get("commit") == data["commit_sha"]}
    if "commit_reviews" in data:
        return False
    if "base_commit_sha" in data:
        if not isinstance(data.get("proposal_id"), str):
            return False
        coverage = inputs.get("evidence_coverage")
        record = coverage.get(data["proposal_id"]) if isinstance(coverage, dict) else None
        keys = ("revision", "base_commit_sha", "evidence_sha256", "manifest_sha256")
    elif "batch_id" in data:
        return (
            data["batch_id"] == inputs.get("b_version")
            and "manifest_sha256" in data
            and data["manifest_sha256"] == inputs.get("manifest_sha256")
            and "scope_hash" in data
            and data["scope_hash"] == inputs.get("scope_hash")
        )
    else:
        if not isinstance(data.get("commit_sha"), str) or data["commit_sha"] != inputs.get(
            "c_commit"
        ):
            return False
        record = inputs.get("commit_review")
        keys = ("proposal_id", "revision", "manifest_sha256", "evidence_sha256")
    return (
        _has_revision(data)
        and _has_revision(record)
        and all(k in data for k in keys)
        and record == {k: data[k] for k in keys}
    )


def check_approvals(session, pid, inputs):
    # Runtime withdrawals are mirrored onto the public proposal. The builder has
    # no grants on private clues or signals, even during the final switch.
    from semantica_agent.modules.distillation.models import DistillationProposal as Proposal

    revoked = set(
        session.scalars(
            select(Proposal.proposal_id).filter_by(
                project_id=pid, commit_error_code="SOURCE_REVOKED"
            )
        )
    )
    if revoked and any(
        r.get("proposal_id") in revoked
        for r in (
            *inputs.get("reviews", {}).values(),
            *inputs.get("asset_reviews", {}).values(),
            *inputs.get("evidence_manifest", []),
        )
    ):
        raise AppError.conflict("SOURCE_REVOKED", "来源已撤回，请重新核验")
    if "evidence_approvals" not in inputs:
        return
    live = approvals(session, pid)
    frozen = inputs["evidence_approvals"]
    if live != frozen or not all(map(_has_revision, frozen)):
        raise AppError.conflict("BUILD_INPUT_CHANGED", "获批证据已变更")
    active = {item["proposal_id"] for item in inputs["evidence_manifest"]}
    for a in live:
        if a["proposal_id"] not in active:
            continue
        row = session.get(BackgroundJob, a["build_job_id"])
        if (
            not row
            or row.project_id != pid
            or row.kind != "s07_build"
            or not matches_approval(row, json.loads(row.payload_json), a)
        ):
            raise AppError.conflict("BUILD_INPUT_INVALID", "证据事件与审批不符")
        if row.state != "succeeded":
            actor = resolve_job_actor(
                session, user_id=row.user_id, job_id=row.job_id, project_id=pid
            )
            for permission in ("distill:manage", "knowledge:assets", "builds:manage"):
                require_permission(actor, permission, project_id=pid)


def require_coldstart_event(session, project, inputs):
    """Compare the current A/B/C heads with the compiled inputs under the project lock."""
    from ..documents.snapshots import current_snapshot_ref

    pid = project.project_id
    batch = latest_delivered_batch(session, pid)
    if (
        project.project_type != "warehouse"
        or (project.git_head or "empty_tree") != "empty_tree"
        or current_snapshot_ref(session, pid) != "a_snap_empty"
        or not batch
        or batch.snapshot_status != "imported"
        or batch.batch_id != inputs["b_version"]
        or batch.manifest_sha256 != inputs["manifest_sha256"]
        or batch.scope_hash != inputs["scope_hash"]
    ):
        raise AppError.conflict("COLDSTART_NOT_READY", "冷启动输入已变化，请重试")
    event = session.get(BackgroundJob, batch.build_job_id) if batch and batch.build_job_id else None
    if (
        not event
        or event.project_id != pid
        or event.kind != "s07_build"
        or not _owned(session, event)
        or not covered(json.loads(event.payload_json), inputs)
        or inputs["a_version"] != "a_snap_empty"
        or inputs["c_commit"] != "empty_tree"
        or not any(n["zone"] == "B" and n["kind"] == "table" for n in inputs["graph"])
    ):
        raise AppError.conflict("COLDSTART_NOT_READY", "需要已获批且已导入的可查询 B1、空 A 和空 C")


def _pending(*, actionable_only=False, pid=None):
    query = select(BackgroundJob).where(
        BackgroundJob.state == "pending_dispatch",
        BackgroundJob.kind == "s07_build",
        BackgroundJob.job_id.not_in(select(Build.job_id)),
        BackgroundJob.project_id.in_(select(CurrentRelease.project_id)),
    )

    if pid is not None:
        query = query.where(BackgroundJob.project_id == pid)
    if not actionable_only:
        return query
    # Old delivery events remain auditable and participate in rollback fencing.
    # Remove them before enumerating projects and loading any event payloads.
    batch, cfg = DtbPullBatch, DtbPullConfig
    current = select(cfg.project_id, batch.build_job_id).join_from(
        cfg, batch, (batch.project_id == cfg.project_id) & (batch.batch_id == cfg.current_batch_id)
    )
    # Before migration 0071 a delivered batch may still have no explicit pointer.
    legacy = select(cfg.project_id).where(cfg.scope_epoch == 1, cfg.current_batch_id.is_(None))
    if pid is not None:
        current = current.where(cfg.project_id == pid)
        legacy = legacy.where(cfg.project_id == pid)
    return query.where(
        (BackgroundJob.input_version != B_EVENT_VERSION)
        | tuple_(BackgroundJob.project_id, BackgroundJob.job_id).in_(current)
        | BackgroundJob.project_id.in_(legacy)
    )


def pending(session: Session, pid: str, *, actionable_only=False) -> list[BackgroundJob]:
    rows = session.scalars(
        _pending(actionable_only=actionable_only, pid=pid).order_by(
            BackgroundJob.created_at.desc(), BackgroundJob.job_id.desc()
        )
    )
    approved = approvals(session, pid)
    return [row for row in rows if _owned(session, row, approved)]


_RECOVERABLE_EVIDENCE_ERRORS = {
    "BUILD_LEASE_LOST",
    "BUILD_BASE_CHANGED",
    "BUILD_INPUT_CHANGED",
    "BUILD_QUEUE_LOCKED",
    "FULL_BUILD_REQUIRED",
    # Submission rechecks approval permissions before another attempt can be bound.
    "IAM_PERMISSION_DENIED",
}

_PRE_BIND_RETRYABLE_ERRORS = {
    "BUILD_QUEUE_LOCKED",
    "BUILD_INPUT_CHANGED",
    "BUILD_BASE_CHANGED",
    "SNAPSHOT_STALE",
    "SNAPSHOT_NOT_DELIVERED",
    "FULL_BUILD_REQUIRED",
}


def _safe_receipt(raw: str | None) -> dict | None:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _stop_reason(session, event, receipt: dict | None):
    if receipt is None:
        return "BUILD_INPUT_INVALID"
    if "attempt_job_id" not in receipt:
        return None
    attempt_id = receipt.get("attempt_job_id")
    if (
        not isinstance(attempt_id, str)
        or not attempt_id
        or len(attempt_id) > 128
        or not attempt_id.isascii()
    ):
        return "BUILD_INPUT_INVALID"
    job = session.get(BackgroundJob, attempt_id)
    if not job or job.project_id != event.project_id or job.kind != "s07_build":
        return "BUILD_INPUT_INVALID"
    if job.state != "failed":
        return None
    if job.error_code and job.error_code not in _RECOVERABLE_EVIDENCE_ERRORS:
        return job.error_code
    if event.attempt >= event.max_attempts:
        return job.error_code or "MAX_ATTEMPTS_EXCEEDED"
    return None


def actionable(session, pid, *, reconcile=False):
    """Keep superseded events auditable without rebuilding their replacements every tick."""
    from semantica_agent.modules.projects.models import Project

    from .policy import baseline
    from .usecases import current_id

    events = pending(session, pid, actionable_only=True)
    if not events:
        return []
    head = session.get(Project, pid).git_head
    batch = latest_delivered_batch(session, pid)
    current = None
    known = set()
    result = []
    for event in events:
        data = json.loads(event.payload_json)
        receipt = _safe_receipt(event.result_json)
        if receipt and receipt.get("manual_publish"):
            continue
        if "batch_id" in data and (not batch or batch.batch_id != data["batch_id"]):
            continue
        if "commit_sha" in data and data["commit_sha"] != head:
            continue
        if "base_commit_sha" in data:
            reason = _stop_reason(session, event, receipt)
            if reason:
                if reconcile:
                    event.state = "needs_reconcile"
                    event.error_code = reason
                    event.updated_at = _utc_now()
                continue
            if current is None:
                current = baseline(session, pid, current_id(session, pid))
                known = {a["build_job_id"] for a in current.get("evidence_approvals", [])}
            if event.job_id in known and not covered(data, current):
                continue
        result.append(event)
    return result


def bind(
    session: Session,
    pid: str,
    ids: list[str],
    actor,
    existing: Build | None,
    fingerprint: str,
    inputs: dict,
):
    """Under the project lock, bind exactly the set observed before compilation."""
    events = actionable(session, pid, reconcile=True)
    if not events or ids != [e.job_id for e in events] or actor.user.user_id != events[0].user_id:
        raise AppError.conflict("BUILD_INPUT_CHANGED", "待构建来源已变化")
    covered_events = [e for e in events if covered(json.loads(e.payload_json), inputs)]
    if not covered_events:
        raise AppError.conflict("BUILD_INPUT_CHANGED", "当前清单未覆盖待构建来源")
    if existing:
        complete_covered(session, existing)
        return None
    # Count covered automatic submissions in the same transaction as attempt_job_id.
    # The outbox row is never claimed by a worker. Its build has a separate retry budget.
    for event in covered_events:
        if "base_commit_sha" in json.loads(event.payload_json):
            event.attempt += 1
    leader = covered_events[0]
    # The evidence outbox survives a failed or fenced attempt. Only the switch consumes it.
    if "base_commit_sha" in json.loads(leader.payload_json):
        return None
    leader.input_version = fingerprint
    leader.updated_at = _utc_now()
    return leader


def complete_covered(session: Session, build: Build):
    """Under publication lock, acknowledge pre-baseline events already included in the release."""
    inputs = json.loads(build.manifest)
    pid = build.project_id
    events = pending(session, pid, actionable_only=True)
    approved = approvals(session, pid)
    # A newer equivalent delivery can move the dispatch pointer before publication.
    if batch_id := inputs.get("b_version"):
        source = select(DtbPullBatch.build_job_id).filter_by(project_id=pid, batch_id=batch_id)
        pinned = session.scalar(
            select(BackgroundJob)
            .outerjoin(Build, Build.job_id == BackgroundJob.job_id)
            .where(
                BackgroundJob.job_id == source.scalar_subquery(),
                BackgroundJob.project_id == pid,
                BackgroundJob.kind == "s07_build",
                BackgroundJob.state == "pending_dispatch",
                Build.job_id.is_(None),
            )
        )
        if pinned and pinned not in events and _owned(session, pinned, approved):
            events.append(pinned)
    # A manual or subsequent build that covers a previously failed evidence-only outbox
    # event must acknowledge it so proposals reflect effective=True, while preserving
    # explicit ROLLBACK_PAUSED fences.
    reconciled_evidence = session.scalars(
        select(BackgroundJob)
        .outerjoin(Build, Build.job_id == BackgroundJob.job_id)
        .where(
            BackgroundJob.project_id == pid,
            BackgroundJob.kind == "s07_build",
            BackgroundJob.state == "needs_reconcile",
            (BackgroundJob.error_code.is_(None))
            | (BackgroundJob.error_code != "ROLLBACK_PAUSED"),
            Build.job_id.is_(None),
        )
    )
    for row in reconciled_evidence:
        if row not in events and "base_commit_sha" in json.loads(row.payload_json):
            if _owned(session, row, approved):
                events.append(row)
    for event in events:
        data = json.loads(event.payload_json)
        if covered(data, inputs):
            event.state = "succeeded"
            event.error_code = None
            event.result_json = json.dumps({"merged_into": build.job_id})
            event.updated_at = _utc_now()


def _reconcile(session: Session):
    merged = session.scalars(
        select(BackgroundJob).where(
            BackgroundJob.state == "queued",
            BackgroundJob.kind == "s07_build",
            BackgroundJob.result_json.is_not(None),
            BackgroundJob.job_id.not_in(select(Build.job_id)),
        )
    )
    for row in merged:
        target = json.loads(row.result_json).get("merged_into")
        if not target:
            continue
        job = session.get(BackgroundJob, target)
        if job and job.project_id == row.project_id and job.state in ("failed", "succeeded"):
            build = session.get(Build, target)
            if (
                job.state == "succeeded"
                and build
                and build.project_id == row.project_id
                and build.stage == "published"
                and _owned(session, row)
                and covered(json.loads(row.payload_json), json.loads(build.manifest))
            ):
                row.state = "succeeded"
            else:
                row.state = "pending_dispatch"
                row.result_json = None
            row.updated_at = _utc_now()


def drain(engine: Engine, settings: Settings) -> None:
    """Submit the latest sources for each idle project, upgrading incompatible baselines."""
    from .usecases import active_job, submit_build

    engine = engine.execution_options(zone_a_root=settings.resolved_zone_a_snapshot_root)
    factory = create_session_factory(engine)
    with factory.begin() as session:
        _reconcile(session)
        projects = list(
            session.scalars(
                _pending(actionable_only=True)
                .with_only_columns(BackgroundJob.project_id)
                .distinct()
            )
        )
    for pid in projects:
        trigger_id = None
        trigger_user_id = None
        trigger_evidence = False
        try:
            with factory.begin() as session:
                lock_project(session, pid)
                if active_job(session, pid):
                    continue
                events = actionable(session, pid, reconcile=True)
                if not events:
                    continue
                trigger = events[0]
                trigger_id = trigger.job_id
                trigger_user_id = trigger.user_id
                trigger_evidence = "base_commit_sha" in json.loads(trigger.payload_json)
                event_ids = [row.job_id for row in events]
            with factory() as session:
                actor = resolve_job_actor(
                    session, user_id=trigger_user_id, job_id=trigger_id, project_id=pid
                )
                require_permission(actor, "builds:manage", project_id=pid)
            reason = f"来源更新 · 合并 {len(event_ids)} 项请求"
            for mode in ("incremental", "full"):
                try:
                    submit_build(
                        engine,
                        settings,
                        pid,
                        actor,
                        BuildInput(mode=mode, trigger_reason=reason),
                        trigger_id,
                        event_ids=event_ids,
                    )
                except AppError as exc:
                    if mode == "incremental" and exc.code == "FULL_BUILD_REQUIRED":
                        continue
                    raise
                break
        except AppError as exc:
            if (
                trigger_id is None
                or exc.status_code in (401, 403)
                or exc.status_code >= 500
                or exc.code in _PRE_BIND_RETRYABLE_ERRORS
                or (not trigger_evidence and exc.code == "BUILD_INPUT_INVALID")
            ):
                continue
            with factory.begin() as session:
                lock_project(session, pid)
                failed = session.scalar(
                    _pending().where(BackgroundJob.job_id == trigger_id).with_for_update()
                )
                if failed:
                    failed.state = "needs_reconcile" if trigger_evidence else "failed"
                    failed.error_code = exc.code
                    failed.updated_at = _utc_now()
