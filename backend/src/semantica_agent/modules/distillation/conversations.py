"""Authorized, reviewable conversation clues for S11."""

from dataclasses import dataclass
from typing import Literal

from sqlalchemy import literal, select, union_all

from semantica_agent.core.errors import AppError
from semantica_agent.modules.builds.models import Build, CurrentRelease
from semantica_agent.modules.chat.models import ChatRun, ChatSession
from semantica_agent.modules.evaluation import sanitize
from semantica_agent.modules.evaluation.models import Ticket, Transfer
from semantica_agent.modules.iam.usecases import _as_utc

from .feedback import Feedback, Mention, checked


@dataclass(frozen=True)
class Clue:
    source_ref: str
    question: str
    reason: str
    terms: list[str]
    references: list[str]
    kind: Literal["clarification", "correction", "ticket"]
    target: str


def _events(uid, pid, release_id, *, require_current: bool = True):
    # Select scalar projections, never load transcripts or attachment manifests.
    def source(kind, time, tie, ref, question, detail, target=None):
        stmt = (
            select(
                ChatRun.message_id,
                literal(kind).label("kind"),
                time.label("occurred"),
                tie.label("tie"),
                ref.label("reference"),
                question.label("question"),
                detail.label("detail"),
                (literal("") if target is None else target).label("target"),
            )
            .select_from(ChatRun)
            .join(ChatSession, ChatSession.session_id == ChatRun.session_id)
            .join(Build, Build.release_id == ChatRun.release_id)
        )
        if require_current:
            stmt = stmt.join(CurrentRelease, CurrentRelease.release_id == Build.release_id).where(
                CurrentRelease.project_id == pid
            )
        return stmt.where(
            ChatRun.project_id == pid,
            ChatSession.project_id == pid,
            ChatSession.owner_user_id == ChatRun.user_id,
            ChatRun.status == "completed",
            ChatRun.is_evaluation.is_(False),
            ChatRun.release_id == release_id,
            ChatRun.backend == Build.storage_backend,
            Build.stage == "published",
            Build.project_id == pid,
        )

    corrections = (
        source(
            "correction",
            Mention.created_at,
            Mention.fingerprint,
            Feedback.item_id,
            Mention.fields["question"].as_string(),
            Mention.fields["reason"].as_string(),
            Mention.fields["target_entity_ref"].as_string(),
        )
        .join(Mention, Mention.source_ref == ChatRun.message_id)
        .join(Feedback, Feedback.item_id == Mention.item_id)
        .where(
            ChatRun.user_id == uid,
            Mention.user_id == uid,
            Feedback.project_id == pid,
            Feedback.release_id == release_id,
            Feedback.channel == "correction",
            Feedback.status.in_(
                [
                    "open",
                    "RESOLVED",
                    "UNRESOLVED",
                    "CONFLICTED",
                    "BUDGET_EXHAUSTED",
                    "SOURCE_UNAVAILABLE",
                ]
            ),
        )
    )
    tickets = (
        source(
            "ticket",
            Transfer.created_at,
            Transfer.transfer_id,
            Ticket.ticket_id,
            Ticket.question,
            Ticket.clarification,
        )
        .join(Ticket, Ticket.message_id == ChatRun.message_id)
        .join(Transfer, Transfer.transfer_id == Ticket.evolution_id)
        .where(
            Ticket.project_id == pid,
            Ticket.release_id == release_id,
            Ticket.backend == ChatRun.backend,
            Ticket.voter_id == ChatRun.user_id,
            Ticket.status == "approved",
            Ticket.removed_at.is_(None),
            Ticket.reviewed_at.is_not(None),
            Ticket.reviewer_id.is_not(None),
            Transfer.kind == "evolution",
            Transfer.status == "pending",
            Transfer.ticket_id == Ticket.ticket_id,
            Transfer.project_id == pid,
        )
    )
    # Chat events have no timestamp. Use the immutable turn clock, never the
    # session's mutable last-activity time. Only a completed choice has a label.
    clarifications = source(
        "clarification",
        ChatRun.created_at,
        ChatRun.run_id,
        ChatRun.message_id,
        literal("已选口径适用于哪些业务范围？"),
        ChatRun.resolved_clarification,
    ).where(
        ChatRun.user_id == uid,
        ChatRun.resolved_clarification.is_not(None),
        ChatRun.clarification["selected"].as_string().is_not(None),
    )
    return union_all(corrections, tickets, clarifications).subquery()


def _clue(row):
    question = checked(sanitize.question(row.question))
    terms = [question[:120]]
    if row.kind == "clarification":
        reason = "个人澄清偏好仅供检索，不能作为业务定义。"
        terms = [checked(sanitize.label(row.detail))[:120]]
    elif row.kind == "ticket":
        reason = "审定工单经转交后仅供检索，需另行核对业务依据。"
        if row.detail:
            terms.append(checked(sanitize.label(row.detail))[:120])
    else:
        reason = checked(sanitize.question(row.detail), 400)
    return Clue(
        f"{row.kind}:{row.message_id}",
        question,
        reason,
        terms,
        [row.reference],
        row.kind,
        row.target or "",
    )


def collect(db, *, uid, pid, release_id, start, end, limit, exclude_messages=()) -> list[Clue]:
    events = _events(uid, pid, release_id)
    cols = events.c
    query = (
        select(events)
        .where(cols.occurred >= _as_utc(start), cols.occurred < _as_utc(end))
        .order_by(cols.occurred.desc(), cols.tie)
    )
    seen = set(exclude_messages)
    results = []
    if limit <= 0:
        return results
    for row in db.execute(query.execution_options(yield_per=64)):
        if row.message_id in seen:
            continue
        try:
            results.append(_clue(row))
        except AppError as exc:
            if exc.status_code != 422:
                raise
            continue
        seen.add(row.message_id)
        if len(results) >= min(limit, 1000):
            break
    return results


def still_valid(db, *, uid, pid, release_id, source_ref, require_current: bool = True) -> bool:
    kind, _, mid = source_ref.partition(":")
    events = _events(uid, pid, release_id, require_current=require_current)
    query = select(events).where(events.c.kind == kind, events.c.message_id == mid)
    for row in db.execute(query):
        try:
            _clue(row)
            return True
        except AppError as exc:
            if exc.status_code != 422:
                raise
            continue
    return False
