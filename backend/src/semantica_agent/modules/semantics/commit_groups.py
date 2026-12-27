"""One durable intent and one Git CAS per frozen set of independent reviews."""

import json
from itertools import combinations

from sqlalchemy import select

from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.distillation import usecases as review
from semantica_agent.modules.distillation.approved_evidence import digest
from semantica_agent.modules.distillation.evolution.compiler import (
    PatchFootprint,
    _upstream,
    patches_non_interfering,
)
from semantica_agent.modules.distillation.evolution_models import (
    CliEvolutionClue,
    EvolutionRevisionSource,
    EvolutionSignal,
)
from semantica_agent.modules.distillation.evolution_models import ZoneCCommitGroup as Group
from semantica_agent.modules.distillation.evolution_models import ZoneCCommitGroupMember as Member
from semantica_agent.modules.distillation.models import DistillationDecision as Decision
from semantica_agent.modules.distillation.models import DistillationProposal as Proposal
from semantica_agent.modules.distillation.models import DistillationRevision as Revision
from semantica_agent.modules.distillation.topic_evidence import verify_topics
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.usecases import _as_utc, _utc_now, resolve_job_actor
from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.jobs.usecases import (
    SubmitJobInput,
    live_attempt,
    lock_job,
    require_commit_deadline,
    submit_job_in_session,
)
from semantica_agent.modules.projects import pg_scope

from . import usecases as zone


def reject_held(db, pid, proposal_id, actor, *, permission="knowledge:assets"):
    with pg_scope.authorize_commit_group_hold_check(
        db, project_id=pid, actor_user_id=actor.user.user_id, permission=permission
    ):
        held = db.scalar(
            select(Group.group_id)
            .where(
                Group.project_id == pid,
                Member.project_id == pid,
                Member.proposal_id == proposal_id,
                Group.group_id == Member.group_id,
                Group.state.in_(("OPEN", "SEALED", "COMMITTING", "NEEDS_RECONCILE")),
            )
            .limit(1)
        )
    if held:
        raise AppError.conflict("PROPOSAL_HELD_BY_COMMIT_GROUP", "提案由提交组持有，禁止拆组提交")


def footprint(baseline, files, impact):
    paths = frozenset(f["file_path"] for f in files)
    writes = frozenset(c["ref"] for c in impact["changed_keys"])
    old = {p: zone.load_zone_c(p, f.yaml_content) for p, f in baseline.items()}
    new = old.copy()
    for f in files:
        path = f["file_path"]
        if f["operation"] == "delete":
            new.pop(path, None)
        else:
            new[path] = zone.load_zone_c(path, f["yaml_content"])
    reads = set()
    for docs in (old, new):
        assets = zone.build_assets(docs, include_yaml=False)
        roots = {ref for ref, a in assets.items() if a.file_path in paths}
        reads.update(_upstream(assets, roots))
    return PatchFootprint(paths, writes, frozenset(reads - writes))


def conflicts(footprints):
    for a, b in combinations(sorted(footprints), 2):
        result = patches_non_interfering(footprints[a], footprints[b])
        if not result.compatible:
            yield dict(
                code="GROUP_CROSS_DEPENDENCY",
                proposals=[a, b],
                paths=list(result.overlapping_files),
                refs=sorted(set(result.cross_dependencies + result.overlapping_writes)),
            )


def proof(member, files):
    return dict(
        proposal_id=member.proposal_id,
        revision=member.revision,
        approved_by_user_id=member.approved_by_user_id,
        manifest_sha256=member.manifest_sha256,
        evidence_sha256=member.evidence_sha256,
        file_paths=sorted(f["file_path"] for f in files),
        deleted_paths=sorted(f["file_path"] for f in files if f["operation"] == "delete"),
    )


def hold(db, g, p, r, actor, item, files, fp, request_id, *, cases=()):
    now = _utc_now()
    comment = ("已确认项目知识读者可见。" if item.disclosure == "confirmed" else "") + item.comment
    from semantica_agent.modules.distillation.evolution import clustering

    if g is not None and item.action == "approve":
        # Defer Mention.personal_disposition & EvolutionRejection writes until Git commit lands.
        clustering.stage_group_approval(db, p, r, cases, actor.user.user_id, now)
    else:
        clustering.apply_decision(
            db,
            p,
            r,
            cases,
            actor.user.user_id,
            item.action == "approve",
            item.comment.strip() if item.action == "reject" else comment,
            now,
        )
    if item.action == "reject":
        p.status = "rejected"
        p.rejected_revision = r.revision
        p.rejected_by_user_id = actor.user.user_id
        p.rejected_by_username = actor.user.username
        p.rejected_reason = comment = item.comment.strip()
        p.updated_at = p.rejected_at = now
    else:
        p.status = "approved"
        p.approved_revision = r.revision
        p.approved_by_user_id = actor.user.user_id
        p.approved_by_username = actor.user.username
        p.updated_at = p.approved_at = now
        p.commit_status = "held" if g else "approved"
        p.commit_error_code = None
        p.commit_error_message = None
    decision = review._review_decision(p, r, actor, now, item.action, comment)
    db.add(decision)
    if (
        p.linked_draft_id
        and (draft := db.get(zone.ZoneCDraft, p.linked_draft_id))
        and draft.status != "superseded_by_multifile"
    ):
        draft.status = p.status
        draft.updated_at = now
    zone.record_actor_audit(
        db,
        actor,
        action=f"distillation_proposal_{p.status}",
        outcome="success",
        request_id=request_id,
        now=now,
        reason_code=f"{p.project_id}:{p.proposal_id}:rev{r.revision}",
    )
    db.flush()
    if g:
        if g.state != "OPEN":
            raise AppError.conflict("GROUP_SEALED", "已封组")
        m = Member(
            project_id=g.project_id,
            group_id=g.group_id,
            proposal_id=p.proposal_id,
            revision=r.revision,
            revision_id=r.revision_id,
            decision_id=decision.decision_id,
            approved_by_user_id=p.approved_by_user_id,
            manifest_sha256=r.manifest_sha256,
            evidence_sha256=r.evidence_sha256,
            write_set_json=json.dumps(sorted(fp.write_set)),
            read_set_json=json.dumps(sorted(fp.read_set)),
            state="HELD",
            added_at=now,
        )
        db.add(m)
        return m, p, files


def seal(db, g, held):
    now = _utc_now()
    db.flush()
    if not held or g.state != "OPEN" or any(m.state != "HELD" for m, _, _ in held):
        raise AppError.conflict("GROUP_INCOMPLETE", "审批不完整")
    g.state = "SEALED"
    g.sealed_at = g.updated_at = now
    g.member_count = len(held)
    g.sealed_digest = digest([proof(m, files) for m, _, files in held])
    runs = []
    for m, p, files in held:
        m.state = "SEALED"
        p.commit_status = "queued"
        r = db.get(Revision, m.revision_id)
        run = review._commit_run(
            db, g.project_id, p.proposal_id, r.revision
        ) or zone._new_commit_run(db, p, r, now)
        run.status = "queued"
        run.file_paths_json = json.dumps(sorted(f["file_path"] for f in files))
        run.commit_message = "Apply reviewed commit group"
        run.updated_at = now
        run.error_code = run.error_message = None
        runs.append(run)
    job = submit_job_in_session(
        db,
        SubmitJobInput(
            project_id=g.project_id,
            kind="zone_c_commit",
            dedupe_key="zone_c_commit:group:" + g.group_id,
            input_version=g.sealed_digest,
            payload={"group_id": g.group_id},
        ),
        user_id=g.requested_by_user_id,
        now=now,
    )
    for run in runs:
        run.commit_job_id = job.job_id
    g.commit_job_id = job.job_id
    for _, p, _ in held:
        p.commit_job_id = job.job_id


def _check_cli_clue(db, rev, clue, source_consent_version, *, require_present: bool):
    if (
        not clue
        or clue.project_id != rev.project_id
        or clue.state != "ACTIVE"
        or (source_consent_version is not None and clue.consent_version != source_consent_version)
    ):
        if require_present or (clue and clue.project_id == rev.project_id):
            raise AppError.conflict("SOURCE_REVOKED", "贡献授权已撤回")


def check_sources(db, rev):
    cli_types = ("cli", "cli_clue", "cli_evolution_clue")
    for source in db.scalars(
        select(EvolutionRevisionSource).filter_by(
            project_id=rev.project_id, revision_id=rev.revision_id
        )
    ):
        source_type = (source.source_type or "").lower()
        if source_type in ("zone_a", "document", "zone_a_document") and source.required:
            published = review.require_current_evidence(
                db, rev.project_id, rev.a_snapshot_ref, {source.source_id}
            )
            if (
                not source.source_version
                or published.get(source.source_id) != source.source_version
            ):
                raise AppError.conflict("A_EVIDENCE_STALE", "A 区来源已撤回或变更")
        direct_clue = (
            db.get(CliEvolutionClue, source.source_id, populate_existing=True)
            if source.source_id
            else None
        )
        sig = (
            db.get(EvolutionSignal, source.signal_id, populate_existing=True)
            if source.signal_id
            else None
        )
        sig_clue = (
            db.get(CliEvolutionClue, sig.source_ref, populate_existing=True)
            if sig and sig.project_id == rev.project_id and sig.source_ref
            else None
        )
        if source_type in cli_types:
            clue = (
                direct_clue
                if (direct_clue and direct_clue.project_id == rev.project_id)
                else sig_clue
            )
            _check_cli_clue(db, rev, clue, source.consent_version, require_present=True)
        elif direct_clue and direct_clue.project_id == rev.project_id:
            _check_cli_clue(db, rev, direct_clue, source.consent_version, require_present=True)
        if sig and sig.project_id == rev.project_id:
            payload = json.loads(sig.payload_json or "{}")
            if payload.get("revoked") is True:
                raise AppError.conflict("SOURCE_REVOKED", "贡献授权已撤回")
            is_cli_signal = (sig.channel or "").lower() in cli_types
            if sig_clue and sig_clue.project_id == rev.project_id:
                _check_cli_clue(db, rev, sig_clue, source.consent_version, require_present=True)
            elif is_cli_signal:
                raise AppError.conflict("SOURCE_REVOKED", "贡献授权已撤回")


def validate(db, project, p, r, actor):
    impact = review.verify_review_evidence(r)
    files, _ = review.reviewed_files(r)
    if not files or not r.base_c_commit or impact.get("review_only_blocker"):
        raise AppError.conflict("DISTILL_REVIEW_ONLY_BLOCKED", "无法提交只审项")
    if any(review._review_counts(p, review._review_requirements(r, p))[1:]):
        raise AppError.conflict("DISTILL_REVIEW_BLOCKED", "尚有未解决的阻断项")
    check_sources(db, r)
    review.check_origin(db, project, p, actor)
    verify_topics(db, r, files, impact, fresh=True)
    review._recheck_dependencies(db, project, p, actor, r, impact, files)
    return files, impact


def _lease(db, fence, g):
    fence.check_heartbeat()
    db.flush()
    deadline, now = lock_job(db, fence.job_id)
    job = db.scalar(
        select(BackgroundJob)
        .where(
            live_attempt(fence.job_id, fence.lease_token, fence.attempt, now),
            BackgroundJob.project_id == g.project_id,
            BackgroundJob.kind == "zone_c_commit",
            BackgroundJob.input_version == fence.input_version,
            BackgroundJob.dedupe_key == "zone_c_commit:group:" + g.group_id,
        )
        .execution_options(populate_existing=True)
    )
    if (
        not job
        or g.commit_job_id != job.job_id
        or g.sealed_digest != fence.input_version
        or g.group_id != fence.group_id
        or job.user_id != g.requested_by_user_id
    ):
        raise zone._lost_lease()
    require_commit_deadline(deadline, heartbeat_failed=fence.heartbeat_failed)
    return job


def _lock_group_cases(db, pid, group_id, *, lock_mentions=False, sync_uid=None):
    """Lock #70 Mentions (optional), sync pending Mentions, then lock #80 Cases before #95 Group."""
    from semantica_agent.modules.distillation.evolution_models import EvolutionCase as Case

    proposal_ids = select(Member.proposal_id).filter_by(project_id=pid, group_id=group_id)
    if lock_mentions:
        from sqlalchemy import func

        from semantica_agent.modules.distillation.feedback import Feedback, Mention

        source_ids = select(EvolutionRevisionSource.source_id).where(
            EvolutionRevisionSource.project_id == pid,
            EvolutionRevisionSource.proposal_id.in_(proposal_ids),
        )
        mention_key = func.coalesce(Mention.receipt_id, Mention.fingerprint)
        list(
            db.scalars(
                select(Mention)
                .where(
                    Mention.item_id.in_(select(Feedback.item_id).filter_by(project_id=pid)),
                    mention_key.in_(source_ids),
                )
                .order_by(Mention.fingerprint)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        )
    if sync_uid:
        from semantica_agent.modules.distillation.evolution import clustering

        clustering.sync_pending_mentions(db, pid, sync_uid)
    return list(
        db.scalars(
            select(Case)
            .where(Case.project_id == pid, Case.active_proposal_id.in_(proposal_ids))
            .order_by(Case.case_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    )


def _locked(db, fence, actor, *, manual=False):
    pid = fence.project_id
    actor = zone.lock_revision_actor(db, pid, actor, "distill:manage")
    pg_scope.authorize_evolution_scope(
        db, project_id=pid, actor_user_id=actor.user.user_id, action="write"
    )
    project = zone._require_zone_c_project(db, pid, require_writable=True)
    cases = _lock_group_cases(
        db, pid, fence.group_id, lock_mentions=True, sync_uid=actor.user.user_id
    )
    g = db.scalar(
        select(Group)
        .filter_by(project_id=pid, group_id=fence.group_id, commit_job_id=fence.job_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if (
        not g
        or g.state
        not in (("NEEDS_RECONCILE", "SEALED", "COMMITTING") if manual else ("SEALED", "COMMITTING"))
        or (not manual and g.requested_by_user_id != actor.user.user_id)
        or g.sealed_digest != fence.input_version
    ):
        raise zone._lost_lease()
    members, proposals = _lock_members(db, g)
    if manual and g.state in ("SEALED", "COMMITTING"):
        job = db.get(BackgroundJob, fence.job_id, with_for_update=True, populate_existing=True)
        if not job or job.project_id != pid or job.state not in ("failed", "needs_reconcile"):
            raise AppError.conflict("GROUP_NOT_RECOVERABLE", "提交任务仍在运行或状态已变化")
    return project, g, members, proposals, actor, cases


def _lock_members(db, g):
    pid = g.project_id
    member_query = select(Member).filter_by(project_id=pid, group_id=g.group_id)
    proposal_ids = member_query.with_only_columns(Member.proposal_id)
    proposals = {
        p.proposal_id: p
        for p in db.scalars(
            select(Proposal)
            .where(
                Proposal.project_id == pid,
                Proposal.proposal_id.in_(proposal_ids)
                | (Proposal.commit_job_id == g.commit_job_id),
            )
            .order_by(Proposal.proposal_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    }
    for model, pk, fk in (
        (Revision, Revision.revision_id, Member.revision_id),
        (Decision, Decision.decision_id, Member.decision_id),
    ):
        db.scalars(
            select(pk)
            .where(model.project_id == pid, pk.in_(member_query.with_only_columns(fk)))
            .order_by(pk)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).all()
    members = db.scalars(
        member_query.order_by(Member.proposal_id, Member.revision)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).all()
    _runs(db, g, lock=True)
    return members, proposals


def _runs(db, g, *, lock=False):
    run = zone.ZoneCCommitRun
    stmt = (
        select(run)
        .filter_by(project_id=g.project_id, commit_job_id=g.commit_job_id)
        .order_by(run.commit_run_id)
    )
    if lock:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    return {(r.proposal_id, r.revision): r for r in db.scalars(stmt)}


def _verify(
    db,
    project,
    g,
    members,
    proposals,
    actor,
    *,
    cases=(),
    allow_revoked_post_git=False,
    post_git=False,
):
    require_permission(actor, "knowledge:assets", project_id=g.project_id)
    if g.delivery_mode == "approve_publish":
        require_permission(actor, "builds:manage", project_id=g.project_id)
    stale = AppError.conflict("GROUP_MEMBER_CHANGED", "组成员或审批已变更")
    if (
        not members
        or len(proposals) != len(members)
        or len(members) != g.member_count
        or (project.git_head or "empty_tree") != g.base_c_commit
    ):
        raise stale
    baseline = zone.load_baseline_file_records(db, g.project_id)
    parts = []
    footprints = {}
    revoked_members: set[str] = set()
    for m in members:
        p = proposals.get(m.proposal_id)
        if not allow_revoked_post_git and p and p.commit_error_code == "SOURCE_REVOKED":
            raise AppError.conflict(
                "SOURCE_REVOKED", "贡献授权已撤回", data={"proposal_ids": [m.proposal_id]}
            )
        if (
            not p
            or m.state != "SEALED"
            or p.status != "approved"
            or p.current_revision != m.revision
            or p.approved_revision != m.revision
            or p.commit_job_id != g.commit_job_id
            or p.approved_by_user_id != m.approved_by_user_id
        ):
            raise stale
        r = review._current_revision(db, p)
        d = db.get(Decision, m.decision_id, populate_existing=True)
        if (
            not d
            or d.action != "approve"
            or d.base_c_commit != r.base_c_commit
            or d.base_commits_json != r.base_commits_json
            or d.manifest_version != r.manifest_version
            or d.reviewer_user_id != m.approved_by_user_id
            or r.revision_id != m.revision_id
            or any(
                getattr(m, k) != getattr(obj, k)
                for obj in (d, r)
                for k in (
                    "project_id",
                    "proposal_id",
                    "revision",
                    "manifest_sha256",
                    "evidence_sha256",
                )
            )
        ):
            raise stale
        if allow_revoked_post_git:
            impact = review.verify_review_evidence(r)
            files, _ = review.reviewed_files(r)
            if not files or not r.base_c_commit or impact.get("review_only_blocker"):
                raise AppError.conflict("DISTILL_REVIEW_ONLY_BLOCKED", "无法提交只审项")
            try:
                check_sources(db, r)
                review.check_origin(db, project, p, actor)
                verify_topics(db, r, files, impact, fresh=True)
                review._recheck_dependencies(db, project, p, actor, r, impact, files)
            except AppError as exc:
                if exc.code in ("SOURCE_REVOKED", "A_EVIDENCE_STALE", "TOPIC_SOURCE_WITHDRAWN"):
                    revoked_members.add(m.proposal_id)
                else:
                    raise
        else:
            try:
                files, impact = validate(db, project, p, r, actor)
                if not post_git:
                    from semantica_agent.modules.distillation.evolution import clustering

                    prop_cases = [c for c in cases if c.active_proposal_id == p.proposal_id]
                    clustering.check_decision(db, p, r, prop_cases, actor.user.user_id, True)
            except AppError as exc:
                if exc.code == "SOURCE_REVOKED":
                    raise AppError.conflict(
                        "SOURCE_REVOKED",
                        exc.message,
                        data={"proposal_ids": [m.proposal_id]},
                    ) from exc
                raise
        if impact.get("evidence_only"):
            raise stale
        footprints[m.proposal_id] = footprint(baseline, files, impact)
        parts.append((m, p, r, files))
    reviews = [proof(m, files) for m, _, _, files in parts]
    if digest(reviews) != g.sealed_digest or any(conflicts(footprints)):
        raise stale
    files = [f for *_, batch in parts for f in batch]
    combined = zone.validate_zone_c_batch_overlay(
        baseline_files=baseline,
        project_type=project.project_type,
        changes=[
            zone.BatchFileChangeInput(
                file_path=f["file_path"], operation=f["operation"], yaml_content=f["yaml_content"]
            )
            for f in files
        ],
        pending_history=lambda refs: zone.pending_history(db, g.project_id, refs),
    )
    if not combined.valid:
        raise stale
    return parts, reviews, files, {p: f.yaml_content for p, f in baseline.items()}, revoked_members


def _trailers(g, reviews):
    return {
        "Semantica-Protocol": "commit-group-v2",
        "Semantica-Project": g.project_id,
        "Semantica-Group": g.group_id,
        "Semantica-Members": ",".join(
            f"{r['proposal_id']}@{r['revision']}={digest(r)}" for r in reviews
        ),
        "Semantica-Manifest-SHA256": g.sealed_digest,
    }


def _matches(repo, g, trailers, tree):
    oid = g.prepared_commit_oid
    if not oid or repo.get_head_sha() != oid:
        return False
    parents = repo._run_git(["show", "-s", "--format=%P", oid]).stdout.split()
    message = repo._run_git(["show", "-s", "--format=%B", oid]).stdout.rstrip("\n")
    suffix = "\n\n" + "\n".join(f"{k}: {v}" for k, v in trailers.items())
    if parents != (
        [] if g.base_c_commit == "empty_tree" else [g.base_c_commit]
    ) or not message.endswith(suffix):
        return False
    head = repo.inspect_head_commit()
    return (
        head
        and head.commit_sha == oid
        and not head.has_non_zone_c_changes
        and repo.read_tree(oid) == tree
        and repo.get_head_sha() == oid
    )


def _terminal(db, g, members, proposals, code, uncertain, *, offending_ids=None, cases=()):
    g.state = "NEEDS_RECONCILE" if uncertain else "ABORTED"
    g.error_code = code
    g.updated_at = _utc_now()
    if not uncertain:
        for m in members:
            m.state = "ABORTED"
    for run in _runs(db, g).values():
        run.status = "needs_reconcile" if uncertain else "failed"
        run.updated_at = g.updated_at
        run.error_code = code
        run.error_message = "提交组需重新核验"
    for p in proposals.values():
        if p.commit_job_id == g.commit_job_id:
            p.commit_status = "needs_reconcile" if uncertain else "failed"
            if code == "SOURCE_REVOKED":
                is_offender = (
                    p.proposal_id in offending_ids
                    if offending_ids is not None
                    else p.commit_error_code == "SOURCE_REVOKED"
                )
                p.commit_error_code = "SOURCE_REVOKED" if is_offender else "GROUP_ABORTED"
            else:
                p.commit_error_code = code
            if not uncertain:
                p.status = "pending_review"
                p.approved_revision = None
                p.approved_by_user_id = None
                p.approved_by_username = None
                p.approved_at = None
                p.commit_job_id = None
    if not uncertain and cases:
        from semantica_agent.modules.distillation.evolution import clustering

        clustering.reopen_aborted_cases(db, cases, g.updated_at)


def _stop(db, g, members, proposals, fence, code, uncertain, *, offending_ids=None, cases=()):
    _terminal(db, g, members, proposals, code, uncertain, offending_ids=offending_ids, cases=cases)
    # run_claimed_job recognizes these two fenced terminal outcomes. Keep the
    # more specific validation reason on the group and all affected proposals.
    job = _lease(db, fence, g)
    deadline = job.lease_until
    job.state = "needs_reconcile" if uncertain else "failed"
    job.error_code = "COMMIT_RECONCILE_MISMATCH" if uncertain else "BASE_COMMIT_STALE"
    job.error_message = "提交组已停止，请重新核对"
    job.updated_at = g.updated_at
    job.lease_token = job.lease_until = None
    db.flush()
    require_commit_deadline(deadline, heartbeat_failed=fence.heartbeat_failed)
    db.commit()
    raise AppError.conflict(job.error_code, job.error_message)


def finish_failed_group(
    engine, pid, jid, gid, code, *, settings=None, fence=None, attempt=None, revoked=False
):
    """Start from the project after a failed CAS transaction has released its job lock."""
    from contextlib import nullcontext

    from semantica_agent.modules.warehouse.publication import lock_project

    factory = create_session_factory(engine)
    repo = None
    if settings:
        with factory() as db:
            project = db.get(zone.Project, pid)
            repo = zone._resolve_git_adapter(
                engine, project, zone_c_git_root=settings.resolved_zone_c_git_root
            )
    with repo.project_lock() if repo else nullcontext(), factory.begin() as db:
        lock_project(db, pid)
        project = pg_scope.authorize_commit_cleanup(db, project_id=pid, job_id=jid, group_id=gid)
        cases = _lock_group_cases(db, pid, gid)
        g = db.scalar(
            select(Group)
            .filter_by(project_id=pid, group_id=gid, commit_job_id=jid)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if not g or g.state not in ("SEALED", "COMMITTING"):
            return
        members, proposals = _lock_members(db, g)
        uncertain = bool(g.prepared_commit_oid)
        if repo:
            try:
                head = repo.get_head_sha()
                uncertain = head != project.git_head or (
                    not head and not zone.verified_empty_repository(repo)
                )
            except (AppError, OSError, ValueError):
                uncertain = True
        job = db.get(BackgroundJob, jid, with_for_update=True, populate_existing=True)
        if (
            not job
            or job.project_id != pid
            or job.input_version != g.sealed_digest
            or job.user_id != g.requested_by_user_id
        ):
            return
        if revoked:
            if job.state not in ("pending_dispatch", "queued") and not (
                job.state == "running"
                and job.lease_until
                and zone._utc_now() >= _as_utc(job.lease_until)
            ):
                return
        elif fence:
            hb = getattr(fence, "heartbeat_failed", None)
            hb_failed = hb.is_set() if hasattr(hb, "is_set") else bool(hb)
            if (
                hb_failed
                or job.state != "running"
                or (job.attempt, job.lease_token) != (fence.attempt, fence.lease_token)
                or not job.lease_until
                or _as_utc(job.lease_until) <= _utc_now()
            ):
                return
        elif job.state not in ("failed", "needs_reconcile") or job.attempt != attempt:
            return
        deadline = job.lease_until
        _terminal(db, g, members, proposals, code, uncertain, cases=cases)
        job.state = "needs_reconcile" if uncertain else "failed"
        job.lease_until = job.lease_token = None
        job.updated_at = g.updated_at
        job.error_code = (
            ("COMMIT_RECONCILE_MISMATCH" if uncertain else "BASE_COMMIT_STALE") if fence else code
        )
        job.error_message = "提交组需重新核验"
        if fence:
            db.flush()
            require_commit_deadline(
                deadline, heartbeat_failed=hb if hasattr(hb, "is_set") else None
            )
        return job.state


def ready_group(engine, settings, row, gid):
    if not isinstance(gid, str) or row.dedupe_key != "zone_c_commit:group:" + gid:
        return False
    try:
        with create_session_factory(engine)() as db:
            pg_scope.authorize_evolution_scope(
                db, project_id=row.project_id, actor_user_id=row.user_id
            )
            group = db.get(Group, gid)
            if (
                not group
                or group.project_id != row.project_id
                or group.requested_by_user_id != row.user_id
                or group.commit_job_id != row.job_id
                or group.state not in ("SEALED", "COMMITTING")
                or group.sealed_digest != row.input_version
            ):
                return False
            actor = resolve_job_actor(
                db, user_id=row.user_id, job_id=row.job_id, project_id=row.project_id
            )
            require_permission(actor, "knowledge:assets", project_id=row.project_id)
            if group.delivery_mode == "approve_publish":
                require_permission(actor, "builds:manage", project_id=row.project_id)
            return True
    except AppError as exc:
        if exc.status_code in (401, 403):
            finish_failed_group(
                engine,
                row.project_id,
                row.job_id,
                gid,
                "EXECUTOR_PERMISSION_REVOKED",
                settings=settings,
                revoked=True,
            )
        return False


def reconcile_group(engine, settings, actor, pid, gid):
    with create_session_factory(engine)() as db:
        pg_scope.authorize_evolution_scope(db, project_id=pid, actor_user_id=actor.user.user_id)
        g = db.scalar(select(Group).filter_by(project_id=pid, group_id=gid))
        if not g:
            raise AppError.not_found("GROUP_NOT_FOUND", "提交组不存在")
        job = db.get(BackgroundJob, g.commit_job_id) if g.commit_job_id else None
        recoverable_orphan = (
            g.state in ("SEALED", "COMMITTING")
            and job is not None
            and job.project_id == pid
            and job.state in ("failed", "needs_reconcile")
        )
        if g.state != "NEEDS_RECONCILE" and not recoverable_orphan:
            raise AppError.conflict("GROUP_NOT_RECOVERABLE", "没有可核验的组提交意图")
        fence = zone.CommitFence(g.commit_job_id, 0, "", pid, g.sealed_digest, group_id=gid)
    return execute_group(engine, settings, actor, fence, manual=True)


def _head_changed_or_unverified(base, project) -> bool:
    try:
        head = base.get_head_sha()
    except Exception:
        return True
    if head != project.git_head:
        return True
    if not head and (project.git_head or not zone.verified_empty_repository(base)):
        return True
    return False


def execute_group(engine, settings, actor, fence, *, manual=False):
    factory = create_session_factory(engine)
    with factory() as db:
        project = zone._require_zone_c_project(db, fence.project_id, require_writable=True)
        base = zone._resolve_git_adapter(
            engine, project, zone_c_git_root=settings.resolved_zone_c_git_root
        )
    with base.project_lock(), factory() as db:

        def load(*, allow_revoked=False):
            project, g, members, proposals, fresh, cases = _locked(db, fence, actor, manual=manual)
            post_git = allow_revoked or (base.get_head_sha() != project.git_head)
            try:
                verified = _verify(
                    db,
                    project,
                    g,
                    members,
                    proposals,
                    fresh,
                    cases=cases,
                    allow_revoked_post_git=allow_revoked,
                    post_git=post_git,
                )
            except AppError as exc:
                if manual:
                    raise
                code = "EXECUTOR_PERMISSION_REVOKED" if exc.status_code in (401, 403) else exc.code
                offenders = (
                    set((exc.data or {}).get("proposal_ids") or ())
                    if code == "SOURCE_REVOKED"
                    else None
                )
                _stop(
                    db,
                    g,
                    members,
                    proposals,
                    fence,
                    code,
                    _head_changed_or_unverified(base, project),
                    offending_ids=offenders,
                    cases=cases,
                )
            return project, g, members, proposals, fresh, verified, cases

        head = base.get_head_sha()
        if manual:
            project, g, members, proposals, fresh, cases = _locked(db, fence, actor, manual=True)
            baseline = {
                p: f.yaml_content
                for p, f in zone.load_baseline_file_records(db, g.project_id).items()
            }
            if head == project.git_head:
                if not base.has_verified_parent(project.git_head, g.base_c_commit, baseline) or (
                    not head and (project.git_head or not zone.verified_empty_repository(base))
                ):
                    raise AppError.conflict("COMMIT_RECONCILE_MISMATCH", "父提交无法核验")
                job = db.get(
                    BackgroundJob, fence.job_id, with_for_update=True, populate_existing=True
                )
                if (
                    not job
                    or job.project_id != g.project_id
                    or job.state not in ("failed", "needs_reconcile")
                    or job.input_version != g.sealed_digest
                    or job.dedupe_key != "zone_c_commit:group:" + g.group_id
                ):
                    raise AppError.conflict("GROUP_NOT_RECOVERABLE", "对账状态已变化")
                _terminal(db, g, members, proposals, "COMMIT_NOT_APPLIED", False, cases=cases)
                job.state = "failed"
                job.error_code = "COMMIT_NOT_APPLIED"
                job.error_message = "Git 未切换，已释放提交组"
                job.lease_token = job.lease_until = None
                job.updated_at = g.updated_at
                db.commit()
                return dict(state="aborted", commit_sha=None)
            if not g.prepared_commit_oid or head != g.prepared_commit_oid:
                raise AppError.conflict("COMMIT_RECONCILE_MISMATCH", "HEAD 与组提交意图不符")
            verified = _verify(
                db,
                project,
                g,
                members,
                proposals,
                fresh,
                cases=cases,
                allow_revoked_post_git=True,
                post_git=True,
            )
            parts, reviews, files, baseline, revoked_members = verified
        else:
            project, g, members, proposals, fresh, verified, cases = load()
            parts, reviews, files, baseline, revoked_members = verified
            head = base.get_head_sha()
        if not base.has_verified_parent(project.git_head, g.base_c_commit, baseline) or (
            not head and (project.git_head or not zone.verified_empty_repository(base))
        ):
            if manual:
                raise AppError.conflict("COMMIT_RECONCILE_MISMATCH", "父提交无法核验")
            _stop(db, g, members, proposals, fence, "COMMIT_HEAD_UNKNOWN", True, cases=cases)
        trailers = _trailers(g, reviews)
        recovering = head != project.git_head
        if not recovering:

            def before_ref():
                nonlocal project, g, members, proposals, fresh, parts, cases
                g.state = "COMMITTING"
                g.prepared_commit_oid = repo.attempted_commit_sha
                g.updated_at = _utc_now()
                _lease(db, fence, g)
                db.commit()
                db.expire_all()
                project, g, members, proposals, fresh, rechecked, cases = load()
                parts = rechecked[0]
                if g.prepared_commit_oid != repo.attempted_commit_sha:
                    raise zone._lost_lease()
                _lease(db, fence, g)

            repo = zone._FencedGitAdapter(base.repo_dir, before_ref)
            repo.commit_files_atomically(
                files=[
                    (f["file_path"], None if f["operation"] == "delete" else f["yaml_content"])
                    for f in files
                ],
                expected_head=g.base_c_commit,
                commit_message="Apply reviewed commit group",
                trailers=trailers,
            )
        tree = baseline.copy()
        for f in files:
            if f["operation"] == "delete":
                tree.pop(f["file_path"], None)
            else:
                tree[f["file_path"]] = f["yaml_content"]
        if not _matches(base, g, trailers, tree):
            if manual:
                raise AppError.conflict("COMMIT_RECONCILE_MISMATCH", "Git 树与审批不符")
            _stop(db, g, members, proposals, fence, "COMMIT_RECONCILE_MISMATCH", True, cases=cases)
        runs = _runs(db, g)
        sha = g.prepared_commit_oid
        now = _utc_now()
        parent = project.git_head
        zone._apply_files(db, project, files, sha, fresh.user.user_id, now)
        event = zone._ensure_s07_build_job(
            db,
            dict(
                project_id=g.project_id,
                event_version=2,
                commit_sha=sha,
                group_id=g.group_id,
                manifest_sha256=g.sealed_digest,
                executor_id=fresh.user.user_id,
                commit_reviews=reviews,
            ),
            fresh.user.user_id,
            now,
        )
        if revoked_members:
            event.state = "failed"
            event.error_code = "SOURCE_REVOKED"
            event.error_message = "提交后来源授权已撤回，禁止发布"
            event.result_json = json.dumps({"source_revoked": True})
            event.updated_at = now
        elif g.delivery_mode == "approve_commit":
            event.result_json = json.dumps({"manual_publish": True})
        for m, p, r, batch in parts:
            m.state = "COMMITTED"
            zone._apply_committed_revision_to_db(
                db,
                project=project,
                proposal=p,
                rev=r,
                commit_run=runs.get((p.proposal_id, r.revision)),
                files=batch,
                commit_sha=sha,
                parent_commit_sha=parent,
                commit_message="Apply reviewed commit group",
                actor=fresh,
                request_id=fence.job_id,
                ts=now,
                recovered_from_git=recovering,
                grouped=True,
                group_event=event,
            )
            if p.proposal_id in revoked_members:
                p.commit_error_code = "SOURCE_REVOKED"
            else:
                prop_cases = [c for c in cases if c.active_proposal_id == p.proposal_id]
                if prop_cases:
                    from semantica_agent.modules.distillation.evolution import clustering

                    clustering.finalize_group_approval(
                        db,
                        p,
                        r,
                        prop_cases,
                        fresh.user.user_id,
                        m.approved_by_user_id,
                        "未采纳本次建议",
                        now,
                    )
        g.state = "COMMITTED"
        g.error_code = "SOURCE_REVOKED" if revoked_members else None
        g.committed_sha = sha
        g.updated_at = now
        result = dict(
            commit_sha=sha,
            build_job_id=event.job_id,
            source_revoked=bool(revoked_members),
        )
        if manual:
            db.flush()
            job = db.get(BackgroundJob, fence.job_id, with_for_update=True, populate_existing=True)
            if (
                not job
                or job.state not in ("failed", "needs_reconcile")
                or job.project_id != g.project_id
                or job.input_version != g.sealed_digest
                or job.dedupe_key != "zone_c_commit:group:" + g.group_id
            ):
                raise AppError.conflict("GROUP_NOT_RECOVERABLE", "对账状态已变化")
        else:
            job = _lease(db, fence, g)
        if base.get_head_sha() != sha:
            if manual:
                raise AppError.conflict("COMMIT_RECONCILE_MISMATCH", "HEAD 已变化")
            db.rollback()
            _, g, members, proposals, _, cases = _locked(db, fence, actor)
            _stop(db, g, members, proposals, fence, "COMMIT_RECONCILE_MISMATCH", True, cases=cases)
        deadline = job.lease_until
        job.state = "succeeded"
        job.error_code = job.error_message = None
        job.lease_token = job.lease_until = None
        job.result_json = json.dumps(result)
        job.updated_at = now
        db.flush()
        if not manual:
            require_commit_deadline(deadline, heartbeat_failed=fence.heartbeat_failed)
        db.commit()
        return result
