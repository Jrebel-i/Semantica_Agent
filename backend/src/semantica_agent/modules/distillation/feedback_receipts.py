"""Read-only personal receipt projection and explicit release snapshot writes."""

from sqlalchemy import and_, case, exists, func, or_, select, update

from semantica_agent.core.errors import AppError
from semantica_agent.modules.builds.models import CurrentRelease, Rollback
from semantica_agent.modules.iam.usecases import _as_utc

from .models import DistillationProposal, DistillationRevision


def is_personal_claim_feedback(channel: str, source_kind: str = "") -> bool:
    return channel == "correction" or (channel == "gaps" and source_kind == "mcp_supplement")


def mention_source_kind(mention, row) -> str:
    kind = mention.fields.get("source_kind")
    if kind:
        return kind
    if mention.source_ref.startswith("mcp_corr:"):
        return "mcp_correction"
    if mention.source_ref.startswith("mcp_supp:"):
        return "mcp_supplement"
    if row.channel == "gaps" and not mention.source_ref.startswith("cli_clue:"):
        return "mcp_gap"
    return ""


def _missing():
    return AppError.not_found("FEEDBACK_NOT_FOUND", "未找到本人反馈回执")


def compute_personal_receipt(db, mention, row) -> dict:
    if mention.item_id != row.item_id:
        raise _missing()
    # Also suppress implicit writes from pending changes in the caller's session.
    with db.no_autoflush:
        return _project_receipt(db, mention, row)


def _project_receipt(db, mention, row):
    from semantica_agent.modules.builds.delivery import revision_delivery

    from .evolution.verification import current_effective_proposals

    source_kind = mention_source_kind(mention, row)
    # A gap is a lead. A shared proposal can update the topic, never adopt a gap.
    personal = is_personal_claim_feedback(row.channel, source_kind)
    adoption = (mention.personal_disposition or "undecided") if personal else "undecided"
    release = mention.adopted_release_id if personal else None
    pid = row.project_id
    proposal_id = (
        mention.fields.get("approved_proposal_id")
        or mention.fields.get("reviewed_proposal_id")
        or row.details.get("proposal_id")
    )
    approved_revision = mention.fields.get(
        "approved_revision", mention.fields.get("reviewed_revision")
    )
    proposal = db.get(DistillationProposal, proposal_id) if proposal_id else None
    if proposal and proposal.project_id != pid:
        raise _missing()
    status = "in_review" if proposal else "submitted"
    if not personal and (row.status == "closed" or (proposal and proposal.status == "rejected")):
        status = "not_adopted"
    elif adoption in ("unrelated", "rejected"):
        status = "not_adopted"
        release = None
    elif adoption in ("accepted", "partially_accepted"):
        if (
            proposal
            and proposal.approved_revision
            and proposal.approved_revision == approved_revision
        ):
            commit_sha = proposal.committed_sha
            if proposal.commit_status == "evidence_only":
                commit_sha = db.scalar(
                    select(DistillationRevision.base_c_commit).filter_by(
                        project_id=pid, proposal_id=proposal.proposal_id, revision=approved_revision
                    )
                )
            delivery = revision_delivery(
                db,
                pid,
                proposal.build_job_id or proposal.commit_job_id,
                commit_sha,
                affected=[],
            )
            effective = delivery.effective or proposal_id in current_effective_proposals(
                db, pid, [proposal_id]
            )
            release = (
                release
                or delivery.published_release
                or (delivery.current_release if effective else None)
            )
            if effective:
                status = "adopted_effective"
            elif delivery.waiting_reason == "release_rolled_back":
                status = "rolled_back"
            elif delivery.waiting_reason == "release_superseded":
                status = "superseded"
            elif release:
                current = db.get(CurrentRelease, pid)
                if current and db.scalar(
                    select(Rollback.rollback_id).filter_by(
                        project_id=pid, previous=release, target=current.release_id
                    )
                ):
                    status = "rolled_back"
                else:
                    status = "superseded"
        elif release:
            current = db.get(CurrentRelease, pid)
            if current and current.release_id == release:
                status = "adopted_effective"
            elif current and db.scalar(
                select(Rollback.rollback_id).filter_by(
                    project_id=pid, previous=release, target=current.release_id
                )
            ):
                status = "rolled_back"
            else:
                status = "superseded"
        elif proposal and proposal.current_revision != approved_revision:
            status = "superseded"
    elif proposal and proposal.committed_sha:
        delivery = revision_delivery(
            db,
            pid,
            proposal.build_job_id or proposal.commit_job_id,
            proposal.committed_sha,
            affected=[],
        )
        if delivery.effective or proposal_id in current_effective_proposals(db, pid, [proposal_id]):
            status = "topic_updated"
    created = _as_utc(mention.created_at)
    return dict(
        receipt_id=mention.receipt_id or mention.fingerprint,
        item_id=row.item_id,
        channel=row.channel,
        source_kind=source_kind,
        target_entity_ref=mention.fields.get("target_entity_ref") or None,
        investigation_status=row.status,
        proposal_created=bool(proposal),
        adoption=adoption,
        status=status,
        adopted_release_id=release,
        created_at=created.isoformat(),
        updated_at=(
            max(created, _as_utc(proposal.updated_at)) if proposal else created
        ).isoformat(),
    )


def snapshot_adopted_release(db, mention, release_id, *, adoption, approved_revision):
    """Compare-and-set only the disposition and revision whose delivery was observed."""
    from .feedback import Mention

    if (
        not release_id
        or mention.adopted_release_id
        or adoption not in ("accepted", "partially_accepted")
        or mention.fields.get("approved_revision", mention.fields.get("reviewed_revision"))
        != approved_revision
    ):
        return
    db.execute(
        update(Mention)
        .where(
            Mention.fingerprint == mention.fingerprint,
            Mention.adopted_release_id.is_(None),
            Mention.personal_disposition == adoption,
            Mention.fields == mention.fields
            if db.get_bind().dialect.name == "sqlite"
            else Mention.fields["approved_revision"].as_integer() == approved_revision,
        )
        .values(adopted_release_id=release_id)
        .execution_options(synchronize_session="fetch")
    )


def pending_adoptions():
    from .feedback import Feedback, Mention

    return (
        select(Mention, Feedback)
        .join(Feedback)
        .where(
            Feedback.channel.in_(("correction", "gaps")),
            Mention.personal_disposition.in_(("accepted", "partially_accepted")),
            Mention.adopted_release_id.is_(None),
            Mention.fields["approved_proposal_id"].as_string().is_not(None),
        )
    )


def snapshot_published_adoptions(db, *, project_id: str, release_id: str):
    """Persist adopted_release_id at publication time for all accepted personal claims."""
    from semantica_agent.modules.builds.delivery import revision_delivery

    from .evolution.verification import effective_proposals_in_release
    from .feedback import Feedback

    rows = db.execute(pending_adoptions().where(Feedback.project_id == project_id)).all()
    if not rows:
        return
    effective = effective_proposals_in_release(
        db, project_id, release_id, {m.fields["approved_proposal_id"] for m, _ in rows}
    )
    proposals: dict[str, DistillationProposal | None] = {}
    published_releases: dict[tuple[str, int], str | None] = {}
    for mention, row in rows:
        if not is_personal_claim_feedback(row.channel, mention_source_kind(mention, row)):
            continue
        proposal_id = mention.fields.get("approved_proposal_id")
        approved_revision = mention.fields.get("approved_revision")
        if not proposal_id or not approved_revision:
            continue
        if proposal_id not in proposals:
            proposals[proposal_id] = db.get(DistillationProposal, proposal_id)
        proposal = proposals[proposal_id]
        if (
            not proposal
            or proposal.project_id != project_id
            or proposal.status != "approved"
            or proposal.approved_revision != approved_revision
            or (not proposal.committed_sha and proposal.commit_status != "evidence_only")
        ):
            continue
        cache_key = (proposal_id, int(approved_revision))
        if cache_key not in published_releases:
            commit_sha = proposal.committed_sha
            if proposal.commit_status == "evidence_only":
                commit_sha = db.scalar(
                    select(DistillationRevision.base_c_commit).filter_by(
                        project_id=project_id,
                        proposal_id=proposal.proposal_id,
                        revision=approved_revision,
                    )
                )
            delivery = revision_delivery(
                db,
                project_id,
                proposal.build_job_id or proposal.commit_job_id,
                commit_sha,
                affected=[],
            )
            published_rel = delivery.published_release or (
                delivery.current_release if delivery.effective else None
            )
            first_inherited = None
            if (
                not published_rel
                and proposal_id in effective
                and proposal.commit_status == "committed"
            ):
                from semantica_agent.modules.builds.models import Build
                from semantica_agent.modules.builds.policy import iter_published_summaries

                for build, summary in iter_published_summaries(
                    db, project_id, order_by_job_updated=True
                ):
                    view = summary.delivery
                    if (
                        view.get("project_id") == project_id
                        and view.get("c_commit") == build.c_commit
                        and (proposal_id, int(approved_revision)) in (summary.approval_keys or ())
                    ):
                        first_inherited = db.scalar(
                            select(Build.release_id).filter_by(
                                project_id=project_id, job_id=build.job_id
                            )
                        )
                        if first_inherited:
                            break
            published_releases[cache_key] = (
                published_rel
                if published_rel
                and (
                    delivery.effective
                    or published_rel == release_id
                    or delivery.current_release == release_id
                )
                else (first_inherited or release_id)
                if proposal_id in effective
                else None
            )
        if published_releases[cache_key]:
            snapshot_adopted_release(
                db,
                mention,
                published_releases[cache_key],
                adoption=mention.personal_disposition,
                approved_revision=approved_revision,
            )


def _mcp_sources():
    from semantica_agent.modules.mcp.models import McpSession

    from .feedback import Feedback, Mention

    # Filter before LIMIT using each mention's own source. Unmarked legacy gaps
    # must match an external McpSession, never a Web TurnSession or sibling mention.
    ref = Mention.source_ref
    explicit_kind = func.nullif(Mention.fields["source_kind"].as_string(), "")
    is_external_session = exists(
        select(McpSession.session_hash).where(
            McpSession.session_hash == ref,
            McpSession.project_id == Feedback.project_id,
            McpSession.user_id == Mention.user_id,
        )
    )
    kind = func.coalesce(
        explicit_kind,
        case(
            (ref.startswith("mcp_corr:", autoescape=True), "mcp_correction"),
            (ref.startswith("mcp_supp:", autoescape=True), "mcp_supplement"),
            (is_external_session, "mcp_gap"),
        ),
    )
    return and_(
        ~ref.startswith("cli_clue:", autoescape=True),
        or_(
            (Feedback.channel == "correction")
            & ref.startswith("mcp_corr:", autoescape=True)
            & (kind == "mcp_correction"),
            (Feedback.channel == "gaps")
            & (
                ((kind == "mcp_supplement") & ref.startswith("mcp_supp:", autoescape=True))
                | (kind == "mcp_gap")
            ),
        ),
    )


def list_personal_mcp_receipts(
    db,
    *,
    project_id: str,
    user_id: str,
    receipt_id: str | None = None,
    item_id: str | None = None,
    limit: int = 10,
) -> dict:
    from .feedback import Feedback, Mention

    stmt = (
        select(Mention, Feedback)
        .join(Feedback)
        .where(
            Feedback.project_id == project_id,
            Mention.user_id == user_id,
            Feedback.channel.in_(["correction", "gaps"]),
            _mcp_sources(),
        )
    )
    if receipt_id is not None:
        stmt = stmt.where(or_(Mention.receipt_id == receipt_id, Mention.fingerprint == receipt_id))
        limit = 1
    if item_id is not None:
        stmt = stmt.where(Feedback.item_id == item_id)
    limit = min(50, max(1, limit))
    stmt = stmt.order_by(Mention.created_at.desc(), Mention.fingerprint.desc()).limit(limit + 1)
    with db.no_autoflush:
        rows = db.execute(stmt).all()
        if not rows and (receipt_id is not None or item_id is not None):
            raise _missing()
        return dict(
            items=[compute_personal_receipt(db, mention, row) for mention, row in rows[:limit]],
            has_more=len(rows) > limit,
        )
