"""Read-only S07 progress for a single S11 revision. Never expose build payloads."""

import json
from typing import Literal

from pydantic import BaseModel, Field
from sqlalchemy import select

from semantica_agent.core.errors import AppError
from semantica_agent.modules.distillation.evolution_models import ZoneCCommitGroup as Group
from semantica_agent.modules.distillation.evolution_models import ZoneCCommitGroupMember as Member
from semantica_agent.modules.distillation.models import DistillationProposal as Proposal
from semantica_agent.modules.iam.authz import get_project_effective_permissions, require_permission
from semantica_agent.modules.iam.usecases import resolve_job_actor
from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.projects.pg_scope import evolution_read_scope
from semantica_agent.modules.semantics.models import ZoneCCommit, ZoneCCommitRun

from .models import Build, CurrentRelease, Rollback
from .policy import digest as manifest_digest
from .release_projection import project_release
from .views import live_source_restrictions

WaitingReason = Literal[
    "commit_reconcile_required",
    "commit_failed",
    "dispatch_pending",
    "commit_queued",
    "recovery_incomplete",
    "build_failed",
    "release_rolled_back",
    "release_superseded",
    "build_running",
    "build_queued",
    "event_superseded",
    "initial_full_build_required",
    "build_queue_locked",
    "build_permission_missing",
    "group_open",
    "group_sealed",
    "group_committing",
    "group_aborted",
    "group_needs_reconcile",
    "publish_required",
    "approval_required",
    "handoff_required",
    "evidence_pending",
    "evidence_superseded",
    "source_revoked",
    "source_stale",
    "grain_proof_invalid",
    "join_report_invalid",
    "build_policy_blocked",
    "build_input_changed",
]


class RevisionDelivery(BaseModel):
    eligibility: Literal["eligible", "blocked", "unknown", "not_applicable"] = "unknown"
    blocking_reasons: list[str] = Field(default_factory=list)
    group_id: str | None = None
    evidence_only: bool = False
    effective: bool = False
    current_release: str | None = None
    current_commit: str | None = None
    job_id: str | None = None
    state: str | None = None
    stage: str | None = None
    failure: str | None = None
    build_commit: str | None = None
    published_release: str | None = None
    waiting_reason: WaitingReason | None = None
    available_actions: list[str] = Field(default_factory=list)

    def waiting(self, reason, *actions):
        self.waiting_reason = reason
        self.available_actions = list(actions)
        return self


def _parse_json_obj(raw: str | None) -> dict | None:
    if not raw or not isinstance(raw, str):
        return None
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def parse_manifest_dict(
    raw: str | None,
    *,
    expected_project_id: str | None = None,
    expected_c_commit: str | None = None,
    expected_digest: str | None = None,
    require_digest: bool = False,
) -> dict | None:
    if not raw or not isinstance(raw, str):
        return None
    if require_digest and not expected_digest:
        return None
    if expected_digest is not None and manifest_digest(raw) != expected_digest:
        return None
    parsed = _parse_json_obj(raw)
    if parsed is None:
        return None
    if expected_project_id and parsed.get("project_id") != expected_project_id:
        return None
    c_commit = parsed.get("c_commit")
    if not isinstance(c_commit, str) or not c_commit:
        return None
    if expected_c_commit and c_commit != expected_c_commit:
        return None
    if "b_version" not in parsed or (
        parsed["b_version"] is not None and not isinstance(parsed["b_version"], str)
    ):
        return None
    graph = parsed.get("graph")
    if not isinstance(graph, list) or any(
        not isinstance(node, dict)
        or (node.get("zone") == "C" and not isinstance(node.get("id"), str))
        for node in graph
    ):
        return None
    for dict_key in (
        "topics",
        "quarantine",
        "evidence",
        "evidence_coverage",
        "reviews",
        "asset_reviews",
        "a_policy",
    ):
        if dict_key in parsed and not isinstance(parsed[dict_key], dict):
            return None
    if "evidence_manifest" in parsed and not isinstance(parsed["evidence_manifest"], list):
        return None
    return parsed


def _valid_optional_str(payload: dict, key: str) -> tuple[bool, str | None]:
    if key not in payload:
        return True, None
    val = payload[key]
    if isinstance(val, str) and val:
        return True, val
    return False, None


def _commit_is_ancestor(session, pid: str, ancestor_sha: str, descendant_sha: str) -> bool:
    if not ancestor_sha or not descendant_sha:
        return False
    if ancestor_sha == descendant_sha:
        return True
    rows = session.execute(
        select(ZoneCCommit.commit_sha, ZoneCCommit.parent_commit_sha)
        .where(ZoneCCommit.project_id == pid)
        .distinct()
    ).all()
    parents: dict[str, set[str]] = {}
    for sha, parent in rows:
        if sha and parent:
            parents.setdefault(sha, set()).add(parent)
    visited = {descendant_sha}
    stack = [descendant_sha]
    while stack:
        cur = stack.pop()
        for parent in parents.get(cur, ()):
            if parent == ancestor_sha:
                return True
            if parent not in visited:
                visited.add(parent)
                stack.append(parent)
    return False


def merged_build_covers(
    session,
    pid: str,
    payload: dict,
    commit: str,
    target_c_commit: str | None,
    target_manifest: str | None,
    target_kind: str | None,
    *,
    target_digest: str | None = None,
    target_stage: str | None = None,
) -> bool:
    if target_kind != "s07_build" or not target_c_commit:
        return False
    manifest_dict = parse_manifest_dict(
        target_manifest,
        expected_project_id=pid,
        expected_c_commit=target_c_commit,
        expected_digest=target_digest,
        require_digest=(target_stage == "published"),
    )
    if manifest_dict is None:
        return False
    from .events import covered

    if covered(payload, manifest_dict):
        return True
    if "base_commit_sha" in payload or payload.get("group_id"):
        return False
    return (
        bool(commit)
        and target_c_commit != commit
        and _commit_is_ancestor(session, pid, commit, target_c_commit)
    )


def _commit_progress(session, pid, result, job):
    if job and job.kind == "zone_c_commit":
        job_payload = _parse_json_obj(job.payload_json)
        if job_payload is None:
            return result.waiting("recovery_incomplete", "refresh")
        ok, group_id = _valid_optional_str(job_payload, "group_id")
        if not ok:
            return result.waiting("recovery_incomplete", "refresh")
        result.group_id = group_id
        if result.group_id:
            return result.waiting(
                {
                    "needs_reconcile": "group_needs_reconcile",
                    "failed": "group_aborted",
                    "running": "group_committing",
                }.get(job.state, "group_sealed"),
                "refresh",
            )
        if job.state == "needs_reconcile":
            return result.waiting("commit_reconcile_required", "reconcile_commit")
        if job.state == "failed":
            return result.waiting("commit_failed", "review_commit")
        if job.state == "pending_dispatch":
            return result.waiting("dispatch_pending", "refresh")
        if job.state in ("queued", "running"):
            return result.waiting("commit_queued", "refresh")
        return result.waiting("recovery_incomplete", "refresh")
    # An unreconciled HEAD blocks the whole project. Never attribute another
    # revision's ordinary queue or failure to a proposal without a job ID.
    if session.scalar(
        select(ZoneCCommitRun.commit_run_id)
        .filter_by(project_id=pid, status="needs_reconcile")
        .limit(1)
    ):
        return result.waiting("commit_reconcile_required")
    return result


def _progress(session, pid, result, source, payload, build):
    from .usecases import active_job

    if result.effective or result.waiting_reason == "source_revoked":
        return result
    if result.state == "failed":
        return result.waiting("build_failed", "view_build")
    if result.state == "needs_reconcile":
        return result.waiting("recovery_incomplete", "view_build")
    if (
        build
        and build.release_id
        and session.scalar(
            select(Rollback.rollback_id)
            .filter_by(project_id=pid, previous=build.release_id, target=result.current_release)
            .limit(1)
        )
    ):
        return result.waiting("release_rolled_back", "view_release")
    if (
        build
        and build.stage == "published"
        and result.state == "succeeded"
        and build.release_id
        and result.current_release
        and build.release_id != result.current_release
    ):
        return result.waiting("release_superseded", "view_release")
    if result.state == "running":
        return result.waiting("build_running", "view_build")
    if result.state == "queued":
        return result.waiting("build_queued", "view_build")
    if result.state != "pending_dispatch":
        return result.waiting("recovery_incomplete", "refresh")
    if build is None:
        from .events import actionable

        if "commit_sha" in payload and payload["commit_sha"] != session.get(Project, pid).git_head:
            return result.waiting("event_superseded")
        if not result.current_release:
            return result.waiting("initial_full_build_required", "start_full_build")
        try:
            candidates = actionable(session, pid)
        except AppError:
            return result.waiting("recovery_incomplete", "refresh")
        if not any(row.job_id == source.job_id for row in candidates):
            return result.waiting("recovery_incomplete", "refresh")
        if active_job(session, pid):
            return result.waiting("build_queue_locked", "view_build")
        permissions = ["builds:manage"]
        if "base_commit_sha" in payload:
            permissions.extend(("distill:manage", "knowledge:assets"))
        try:
            actor = resolve_job_actor(
                session, user_id=source.user_id, job_id=source.job_id, project_id=pid
            )
            for permission in permissions:
                require_permission(actor, permission, project_id=pid)
        except AppError as exc:
            if exc.status_code in (401, 403):
                return result.waiting("build_permission_missing", "request_build_permission")
            raise
    return result.waiting("dispatch_pending", "refresh")


_ACTION_PERMISSION = {
    "start_full_build": "builds:manage",
    "view_build": "builds:manage",
    "view_release": "builds:manage",
    "reconcile_commit": "knowledge:assets",
    "review_commit": "distill:manage",
    "request_build_permission": "distill:manage",
    "refresh": "distill:manage",
}


def _group_progress(session, pid, result, viewer, proposal_id, revision):
    if not viewer:
        return
    if proposal_id is None:
        # Legacy S11 detail passes only the event id. In a single-detail session
        # use the attached proposal, never an arbitrary project-wide latest row.
        candidates = [
            p
            for p in session.identity_map.values()
            if isinstance(p, Proposal)
            and p.project_id == pid
            and not p.build_job_id
            and not p.commit_job_id
        ]
        if len(candidates) != 1:
            return
        proposal_id = candidates[0].proposal_id
        revision = candidates[0].current_revision
    proposal = session.get(Proposal, proposal_id)
    if not proposal or proposal.project_id != pid:
        return
    if proposal.status == "approved" and proposal.commit_status == "approved":
        result.waiting("handoff_required", "review_commit")
        return
    permissions = get_project_effective_permissions(viewer, pid)
    if not {"admin:platform", "distill:manage", "knowledge:assets"}.intersection(permissions):
        return
    permission = (
        "distill:manage"
        if {"distill:manage", "admin:platform"}.intersection(permissions)
        else "knowledge:assets"
    )
    with evolution_read_scope(
        session, project_id=pid, actor_user_id=viewer.user.user_id, permission=permission
    ):
        group = session.execute(
            select(Group.group_id, Group.state, Group.error_code)
            .where(
                Group.project_id == pid,
                Member.project_id == pid,
                Member.group_id == Group.group_id,
                Member.proposal_id == proposal_id,
                Member.revision == (revision or proposal.current_revision),
            )
            .order_by(Member.added_at.desc(), Group.group_id.desc())
            .limit(1)
        ).first()
    if group and group.state != "COMMITTED":
        result.group_id = group.group_id
        result.failure = group.error_code
        result.waiting("group_" + group.state.lower(), "refresh")


def revision_delivery(
    session,
    pid,
    event_id,
    commit,
    *,
    affected,
    viewer=None,
    proposal_id=None,
    revision=None,
    settings=None,
):
    result = _delivery(
        session,
        pid,
        event_id,
        commit,
        affected=affected,
        viewer=viewer,
        settings=settings,
    )
    if not event_id and result.waiting_reason != "recovery_incomplete":
        _group_progress(session, pid, result, viewer, proposal_id, revision)
    permissions = get_project_effective_permissions(viewer, pid) if viewer else []
    if (
        result.group_id
        and result.state is None
        and viewer
        and {"admin:platform", "distill:manage", "knowledge:assets"}.intersection(permissions)
    ):
        with evolution_read_scope(
            session,
            project_id=pid,
            actor_user_id=viewer.user.user_id,
            permission="distill:manage"
            if {"admin:platform", "distill:manage"}.intersection(permissions)
            else "knowledge:assets",
        ):
            group = session.execute(
                select(Group.state, Group.error_code).filter_by(
                    project_id=pid, group_id=result.group_id, commit_job_id=event_id
                )
            ).first()
        if group and group.state != "COMMITTED":
            result.failure = group.error_code
            result.waiting("group_" + group.state.lower(), "refresh")
    if "admin:platform" not in permissions:
        result.available_actions = [
            action
            for action in result.available_actions
            if _ACTION_PERMISSION[action] in permissions
        ]
    return result


def delivery_view(session, pid, view, affected, *, actor_user_id, permission):
    """Project a verified release once for the detail or the whole review page."""
    _ = affected
    view = project_release(view)
    _, restrictions = live_source_restrictions(
        session, pid, view, actor_user_id=actor_user_id, permission=permission
    )
    nodes = {n["id"]: n for n in view["graph"] if n.get("zone") == "C"}
    return view, nodes, restrictions


def delivery_hidden(view, blocks, affected):
    # Formal definitions remain explainable when their supporting sources are restricted.
    return any(
        ref in view.get("quarantine", {})
        or (
            ref in blocks
            and (
                ref in view.get("topics", {})
                or (ref.startswith("metric:") and ref not in view.get("evidence", {}))
            )
        )
        for ref in affected
    )


def release_eligibility(result, view, nodes, blocks, affected):
    if not affected:
        result.eligibility = "not_applicable"
        return False, False
    hidden = delivery_hidden(view, blocks, affected)
    result.blocking_reasons = sorted(
        {
            reason
            for ref in affected
            for source in (blocks, view.get("quarantine", {}))
            for reason in source.get(ref, ())
        }
    )
    if result.blocking_reasons:
        result.eligibility = "blocked"
    elif all(ref in nodes for ref in affected):
        if any(nodes[ref].get("sql_eligible") for ref in affected):
            return False, True
        result.eligibility = "not_applicable"
    return hidden, False


def _delivery(session, pid, event_id, commit, *, affected, viewer, settings):
    current = session.scalar(
        select(Build)
        .join(CurrentRelease, CurrentRelease.release_id == Build.release_id)
        .where(CurrentRelease.project_id == pid, Build.project_id == pid)
    )
    result = RevisionDelivery(
        current_release=current.release_id if current else None,
        current_commit=current.c_commit if current else None,
    )
    can_be_eligible = False
    hidden = False
    current_view = (
        parse_manifest_dict(
            current.manifest,
            expected_project_id=pid,
            expected_c_commit=current.c_commit,
            expected_digest=current.published_digest,
            require_digest=True,
        )
        if current
        else None
    )
    if current and current_view is None:
        return result.waiting("recovery_incomplete", "refresh")
    if current and affected:
        perms = get_project_effective_permissions(viewer, pid) if viewer else []
        permission = (
            "distill:manage"
            if {"distill:manage", "admin:platform"}.intersection(perms)
            else ("knowledge:assets" if "knowledge:assets" in perms else "ask:chat")
        )
        try:
            current_view, nodes, blocks = delivery_view(
                session,
                pid,
                current_view,
                affected,
                actor_user_id=viewer.user.user_id if viewer else None,
                permission=permission,
            )
        except (KeyError, TypeError, ValueError, AttributeError, AppError):
            return result.waiting("recovery_incomplete", "refresh")
        hidden, can_be_eligible = release_eligibility(result, current_view, nodes, blocks, affected)
    elif not affected:
        result.eligibility = "not_applicable"
    event = session.get(BackgroundJob, event_id) if event_id else None
    if event_id and (not event or event.project_id != pid):
        return result.waiting("recovery_incomplete", "refresh")
    if not event or event.kind == "zone_c_commit":
        return _commit_progress(session, pid, result, event)
    if not commit or event.kind != "s07_build":
        return result.waiting("recovery_incomplete", "refresh")
    source = event
    build = None
    try:
        payload = json.loads(event.payload_json)
        event_result = json.loads(event.result_json or "{}")
    except (TypeError, ValueError):
        return result.waiting("recovery_incomplete", "refresh")
    if not isinstance(payload, dict) or not isinstance(event_result, dict):
        return result.waiting("recovery_incomplete", "refresh")
    for field_name in ("merged_into", "attempt_job_id"):
        if field_name in event_result and (
            not isinstance(event_result[field_name], str) or not event_result[field_name]
        ):
            return result.waiting("recovery_incomplete", "refresh")
    merged = event_result.get("merged_into")
    ok_group, group_id = _valid_optional_str(payload, "group_id")
    if not ok_group:
        return result.waiting("recovery_incomplete", "refresh")
    result.group_id = group_id
    if event_result.get("source_revoked") or (
        event.state == "failed" and event.error_code == "SOURCE_REVOKED"
    ):
        result.job_id = event_id
        result.state = event.state
        result.failure = event.error_code or "SOURCE_REVOKED"
        return result.waiting("source_revoked")
    if event_result.get("manual_publish") and (not current or current.c_commit != commit):
        return result.waiting("publish_required", "start_full_build")
    if "base_commit_sha" in payload:
        result.evidence_only = True
        from .events import covered

        target = merged or event_result.get("attempt_job_id")
        result.job_id = event_id
        result.state = event.state
        result.failure = event.error_code
        matched = False
        if target:
            build = session.get(Build, target)
            attempt = session.get(BackgroundJob, target)
            if (
                build
                and build.project_id == pid
                and attempt
                and attempt.project_id == pid
                and merged_build_covers(
                    session,
                    pid,
                    payload,
                    commit,
                    build.c_commit,
                    build.manifest,
                    attempt.kind,
                    target_digest=build.published_digest,
                    target_stage=build.stage,
                )
            ):
                matched = True
                result.job_id = target
                result.state = attempt.state
                result.failure = attempt.error_code
                result.stage = build.stage
                result.build_commit = build.c_commit
                result.published_release = build.release_id
        if target and not matched:
            result.effective = False
            return result.waiting("recovery_incomplete", "refresh")
        result.effective = bool(
            current
            and current_view is not None
            and event.state == "succeeded"
            and covered(payload, current_view)
        )
        if result.effective and hidden:
            return result.model_copy(update={"effective": False}).waiting("source_revoked")
        if result.effective and result.eligibility == "unknown" and can_be_eligible:
            result.eligibility = "eligible"
        return _progress(session, pid, result, source, payload, build)
    # A coalesced build can include later revisions. Its retries use the actual Git head.
    target = merged or event_id
    if merged:
        merged_build = session.get(Build, target)
        merged_job = session.get(BackgroundJob, target)
        if (
            not merged_build
            or merged_build.project_id != pid
            or not merged_job
            or merged_job.project_id != pid
            or not merged_build_covers(
                session,
                pid,
                payload,
                commit,
                merged_build.c_commit,
                merged_build.manifest,
                merged_job.kind,
                target_digest=merged_build.published_digest,
                target_stage=merged_build.stage,
            )
        ):
            return result.waiting("recovery_incomplete", "refresh")
        built_commit = merged_build.c_commit
    else:
        built_commit = session.scalar(
            select(Build.c_commit).where(Build.project_id == pid, Build.job_id == target)
        )
    latest = session.execute(
        select(Build, BackgroundJob)
        .join(BackgroundJob)
        .where(
            Build.project_id == pid,
            BackgroundJob.project_id == pid,
            (Build.c_commit == (built_commit or commit)) | (Build.job_id == target),
        )
        .order_by(BackgroundJob.created_at.desc(), Build.job_id.desc())
        .limit(1)
    ).first()
    if latest:
        build, event = latest
        result.effective = bool(
            current
            and current.release_id
            and current.release_id == build.release_id
            and event.state == "succeeded"
            and build.c_commit == (built_commit or commit)
        )
        if result.group_id:
            from .events import covered

            result.effective = bool(
                current and current_view is not None and covered(payload, current_view)
            )
        if result.effective and hidden:
            result.effective = False
            result.waiting("source_revoked")
        if result.effective and result.eligibility == "unknown" and can_be_eligible:
            result.eligibility = "eligible"
        result.stage = build.stage
        result.build_commit = build.c_commit
        # Preserve the original release that first published this commit, even if a later
        # A/B-zone rebuild publishes a newer release_id on the same c_commit.
        original_release = session.scalar(
            select(Build.release_id).where(
                Build.project_id == pid,
                Build.job_id == target,
                Build.stage == "published",
                Build.release_id.is_not(None),
            )
        )
        if not original_release:
            original_release = session.scalar(
                select(Build.release_id)
                .join(BackgroundJob)
                .where(
                    Build.project_id == pid,
                    BackgroundJob.project_id == pid,
                    Build.stage == "published",
                    Build.release_id.is_not(None),
                    Build.c_commit == (built_commit or commit),
                )
                .order_by(BackgroundJob.created_at.asc(), Build.job_id.asc())
                .limit(1)
            )
        if original_release:
            result.published_release = original_release
    result.job_id = event.job_id
    result.state = event.state
    result.failure = event.error_code if event.state == "failed" else None
    return _progress(session, pid, result, source, payload, build)
