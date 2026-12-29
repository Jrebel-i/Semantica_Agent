"""Authorized, reviewable conversation clues for S11."""

import re
from base64 import urlsafe_b64decode, urlsafe_b64encode
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Literal

from sqlalchemy import JSON, Integer, cast, func, literal, select, union_all, update
from sqlalchemy.dialects.postgresql import JSONB

from semantica_agent.core.envelope import as_utc
from semantica_agent.core.errors import AppError
from semantica_agent.modules.builds.models import Build, CurrentRelease
from semantica_agent.modules.chat.models import ChatRun, ChatSession
from semantica_agent.modules.evaluation import sanitize
from semantica_agent.modules.evaluation.models import Ticket, Transfer
from semantica_agent.modules.iam.usecases import _as_utc
from semantica_agent.modules.projects.pg_scope import evolution_read_scope

from .evolution_models import CliEvolutionClue
from .feedback import Feedback, Mention, checked, invalid, redact_contacts, register
from .interaction_traces import interaction_batch, read_trace_body, trace_is_live


@dataclass(frozen=True)
class Clue:
    source_ref: str
    question: str
    reason: str
    terms: list[str]
    references: list[str]
    kind: Literal["clarification", "correction", "ticket", "cli_clue"]
    target: str
    clue_id: str | None = None
    consent_version: int | None = None

    @property
    def dedupe_key(self):
        return f"cli_clue:{self.clue_id}" if self.clue_id else self.source_ref


def _cli_events(pid, release_id, require_current=True):
    # Consent belongs to the project contribution, independently of MCP session lifetime.
    clue = CliEvolutionClue
    query = select(
        clue.clue_id.label("message_id"),
        literal("cli_clue").label("kind"),
        clue.created_at.label("occurred"),
        clue.clue_id.label("tie"),
        clue.clue_id.label("reference"),
        clue.question_redacted.label("question"),
        literal("").label("detail"),
        clue.selected_ref.label("target"),
        clue.consent_version,
    ).where(
        clue.project_id == pid,
        clue.release_id == release_id,
        clue.state == "ACTIVE",
        clue.revoked_at.is_(None),
    )
    if require_current:
        query = query.join(
            CurrentRelease,
            (CurrentRelease.project_id == pid) & (CurrentRelease.release_id == clue.release_id),
        )
    return query


def _cli_ref(key, version):
    # MCP issues 64 hex digits. The mention column fits 64 characters including prefix.
    if re.fullmatch("[0-9a-f]{64}", key):
        encoded = urlsafe_b64encode(bytes.fromhex(key)).decode().rstrip("=")
        return f"cli_clue:~{encoded}.{version}"
    if not re.fullmatch("[A-Za-z0-9_-]{1,44}", key):
        raise AppError.invalid("INVALID_CLUE", "线索编号无效")
    return f"cli_clue:{key}" if version == 1 else f"cli_clue:{key}.{version}"


def decode_cli_ref(source_ref: str) -> tuple[str, int] | None:
    match = re.fullmatch(
        r"cli_clue:(~[\w-]{43}|[\w-]{1,44})(?:\.([1-9][0-9]{0,9}))?", source_ref, re.ASCII
    )
    if not match:
        return None
    key, version = match[1], int(match[2] or 1)
    if key.startswith("~"):
        key = urlsafe_b64decode(key[1:] + "=").hex()
    if version > 2**31 - 1 or _cli_ref(key, version) != source_ref:
        return None
    return key, version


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
                literal(None).cast(Integer).label("consent_version"),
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
    if row.kind == "cli_clue":
        target = checked(row.target, 160, identifier="ref") if row.target else ""
        return Clue(
            _cli_ref(row.message_id, row.consent_version),
            question,
            "CLI 授权澄清仅供检索，不能作为业务定义。",
            terms,
            [f"cli_clue:{row.message_id}@{row.consent_version}"],
            row.kind,
            target,
            row.message_id,
            row.consent_version,
        )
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
    if limit <= 0:
        return []
    # Keep ordinary chat events visible under their original rules. Only the CLI
    # branch needs the extra read scope, whose savepoint suppresses autoflush.
    if db.autoflush:
        db.flush()
    events = _events(uid, pid, release_id)
    with ExitStack() as stack:
        try:
            stack.enter_context(
                evolution_read_scope(
                    db, project_id=pid, actor_user_id=uid, permission="distill:manage"
                )
            )
        except AppError as exc:
            if exc.status_code not in (401, 403) and exc.code != "PROJECT_NOT_READY":
                raise
        else:
            events = union_all(select(events), _cli_events(pid, release_id)).subquery()
        return _collect(db, events, start, end, limit, exclude_messages)


def _collect(db, events, start, end, limit, exclude_messages):
    cols = events.c
    query = (
        select(events)
        .where(cols.occurred >= _as_utc(start), cols.occurred < _as_utc(end))
        .order_by(cols.occurred.desc(), cols.tie)
    )
    seen = set(exclude_messages)
    results = []
    for row in db.execute(query.execution_options(yield_per=64)):
        try:
            clue = _clue(row)
            if (
                row.message_id in seen
                or clue.source_ref.partition(":")[2] in seen
                or clue.dedupe_key in seen
            ):
                continue
            results.append(clue)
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
    if kind == "trace":
        return bool(mid and trace_is_live(db, pid, release_id, mid))
    if kind == "cli_clue":
        decoded = decode_cli_ref(source_ref)
        if not decoded:
            return False
        mid, version = decoded
        with evolution_read_scope(
            db, project_id=pid, actor_user_id=uid, permission="distill:manage"
        ):
            query = _cli_events(pid, release_id, require_current).where(
                CliEvolutionClue.clue_id == mid, CliEvolutionClue.consent_version == version
            )
            row = db.execute(query).one_or_none()
            try:
                return row is not None and _clue(row).source_ref == source_ref
            except AppError as exc:
                if exc.status_code != 422:
                    raise
                return False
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


def scrub_legacy_interactions(db, pid):
    """Remove pre-hardening copies in place without fetching private JSON into Python."""

    def scrub(column):
        label = "完整交互采集"
        if db.get_bind().dialect.name == "postgresql":
            patch = literal(dict(question=label, missing_concepts=[]), type_=JSONB)
            return cast(cast(column, JSONB) + patch, JSON)
        return func.json_set(column, "$.question", label, "$.missing_concepts", func.json("[]"))

    legacy = (
        Feedback.project_id == pid,
        Feedback.channel == "conversation",
        Feedback.details["source_kind"].as_string() == "interaction",
        Feedback.details["trace_id"].as_string().is_(None),
        Feedback.details["missing_concepts"][0].as_string().is_not(None),
    )
    db.execute(
        update(Mention)
        .where(
            Mention.item_id.in_(select(Feedback.item_id).where(*legacy)),
            Mention.source_ref.startswith("trace:"),
        )
        .values(fields=scrub(Mention.fields))
        .execution_options(synchronize_session=False)
    )
    db.execute(
        update(Feedback)
        .where(*legacy)
        .values(details=scrub(Feedback.details))
        .execution_options(synchronize_session=False)
    )


def enqueue_interactions(db, scope, payload, report, cases):
    # Only store a display-safe clue and opaque link. The worker reloads the private
    # body under the current permission and retention rules, including on retry.
    pid = scope["project"].project_id
    scrub_legacy_interactions(db, pid)
    # Keep replay exclusion in SQL even after many thousands of turns.
    excluded = select(func.substr(Mention.source_ref, len("trace:") + 1)).where(
        Mention.item_id.in_(cases), Mention.source_ref.startswith("trace:")
    )
    created = []
    total, registered, traces = interaction_batch(
        db,
        pid,
        scope["release"],
        start=payload.start,
        end=payload.end,
        exclude_ids=excluded,
        limit=payload.limit,
    )
    report.scanned += total
    report.deduplicated += registered
    report.skipped += total - registered - len(traces)
    for trace in traces:
        ref = "trace:" + trace.trace_id
        # Feedback rejects opaque 32-character strings in display text.
        question = f"完整交互采集 · trace:{trace.trace_id[:12]}"
        row, receipt = register(
            db,
            **scope,
            ref=ref,
            question=question,
            reason="结合本轮反馈核对知识缺口。回答与 SQL 仅作调查线索。",
            scope_version=ref,
        )
        row.details = dict(
            row.details,
            source_kind="interaction",
            source_refs=[ref],
            requires_manual_review=True,
            trace_id=trace.trace_id,
            source=trace.source,
            completed_at=as_utc(trace.completed_at).isoformat(),
        )
        if report.register(row, receipt):
            created.append(row.item_id)
    return created


# The investigation callback opens a new session for each pre-model check.
# Carry only the invoking job identity, never a body or a cached authorization.
_investigator = ContextVar("trace_investigator", default=None)


@contextmanager
def investigating_interaction(job, item_id):
    token = _investigator.set((job.project_id, item_id, job.user_id, job.job_id))
    try:
        yield
    finally:
        _investigator.reset(token)


def interaction_context(db, pid, release_id, item_id):
    identity = _investigator.get()
    if not identity or identity[:2] != (pid, item_id) or not release_id:
        raise invalid()
    with db.begin():
        return _interaction_context(db, pid, release_id, item_id, *identity[2:])


def _interaction_context(db, pid, release_id, item_id, uid, job_id):
    ref = db.scalar(
        select(Mention.source_ref)
        .join(Feedback)
        .where(
            Feedback.item_id == item_id,
            Feedback.project_id == pid,
            Feedback.release_id == release_id,
            Feedback.channel == "conversation",
            Mention.source_ref.startswith("trace:"),
        )
    )
    if not ref:
        raise invalid()
    trace = read_trace_body(
        db,
        pid,
        ref.removeprefix("trace:"),
        uid=uid,
        request_id=job_id,
        investigation_release=release_id,
    )
    corrections = []
    if trace.source == "web":
        fields = db.scalars(
            select(Mention.fields)
            .join(Feedback)
            .where(
                Feedback.project_id == pid,
                Feedback.release_id == release_id,
                Feedback.channel == "correction",
                Mention.user_id == trace.user_id,
                Mention.source_ref == trace.turn_id,
            )
            .order_by(Mention.created_at.desc())
            .limit(10)
        )
        corrections = [
            {key: item.get(key) for key in ("target_entity_ref", "reason", "expected_definition")}
            for item in fields
        ]
    return redact_contacts(
        dict(
            question=trace.question,
            answer=trace.answer,
            source=trace.source,
            sql_attempts=[
                {
                    key: value
                    for key, value in attempt.items()
                    if key in ("sql", "status", "verified_status")
                }
                for attempt in trace.sql_attempts
            ],
            corrections=corrections,
        )
    )
