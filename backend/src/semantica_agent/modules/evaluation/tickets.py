"""Capture S10 question and selected evidence, never replay a user's answer or credentials."""

import re
from uuid import uuid4

from sqlalchemy import delete, select

from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import begin_sqlite_write
from semantica_agent.modules.chat.models import ChatRun, ChatSession
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.usecases import _utc_now, lock_membership_writes, resolve_job_actor
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.warehouse.publication import lock_project

from . import sanitize
from .models import Recall, Ticket, Transfer, bind_recall


def missing():
    return AppError.not_found("TICKET_NOT_FOUND", "工单或消息不存在")


def conflict():
    return AppError.conflict("TICKET_CONFLICT", "工单状态已变化，请刷新后重试")


def invalid():
    return AppError.invalid("TICKET_NOT_ELIGIBLE", "仅可收录已完成且口径明确的真实问答")


def authorize(db, uid, pid, permission, *, write=True, lock_iam=False):
    if write:
        begin_sqlite_write(db)
    if lock_iam:
        # Match membership writers' order before resolving either permission.
        lock_membership_writes(db)
        lock_project(db, pid)
    project = db.get(
        Project, pid, with_for_update=write and not lock_iam, populate_existing=write or lock_iam
    )
    actor = resolve_job_actor(db, user_id=uid, job_id="ticket", project_id=pid)
    require_permission(actor, permission, project_id=pid)
    if lock_iam:
        require_permission(actor, "distill:manage", project_id=pid)
    if not project:
        raise missing()
    if project.status != "active" and (write or project.status != "archived"):
        raise conflict()
    return project, actor


def _snapshot(db, project, run, settings):
    if run.is_evaluation or run.status != "completed" or not run.search_done:
        raise invalid()
    refs = set()
    tables = set()
    sql = dialect = None
    terminal = False
    clarification = run.resolved_clarification
    from semantica_agent.modules.chat.journal import frames

    for frame in frames(db, run, 0, settings=settings):
        if frame.event not in {
            "tool.result",
            "hitl.clarification",
            "gap.reported",
            "sql.validated",
            "run.completed",
            "run.failed",
            "run.cancelled",
        }:
            continue
        payload = frame.data
        if payload.get("message_id") != run.message_id:
            raise invalid()
        if frame.event == "tool.result":
            for c in payload.get("citations", []):
                if c.get("release_id") != run.release_id:
                    raise invalid()
                if c["zone"] == "A":
                    refs.add(c["doc_id"])
                elif c["zone"] == "C":
                    ref = c["ref"]
                    if ref.startswith("knowledge:") and c.get("anchor"):
                        ref += "#" + c["anchor"]
                    refs.add(ref)
                elif c["zone"] == "B":
                    tables.add(c["ref"])
        elif frame.event == "run.completed":
            terminal = payload["seq"] == run.seq
        elif frame.event == "hitl.clarification" and clarification:
            continue
        elif frame.event == "sql.validated":
            if not isinstance(payload.get("verification_refs"), list):
                # Older frames cannot prove the dependencies of their original SQL.
                raise invalid()
            checks = payload.get("checks", {})
            if project.project_type != "warehouse" or not all(
                checks.get(key, {}).get("passed") is True
                for key in ("syntax_readonly", "catalog_schema", "partition_filter")
            ):
                raise invalid()
            dialect = payload["dialect"]
            sql = sanitize.sql(payload["sql"], dialect)
            tables.update(checks["catalog_schema"]["tables_verified"])
            refs.update(payload["verification_refs"])
        else:
            raise invalid()
    if not terminal or not (refs or tables) or (tables and project.project_type != "warehouse"):
        raise invalid()
    question = run.content
    for table in sorted(tables, key=len, reverse=True):
        question = re.sub(
            r"(?<![a-zA-Z0-9_.])" + re.escape(table) + r"(?![a-zA-Z0-9_.])", "引用表", question
        )
    return dict(
        question=sanitize.question(question),
        clarification=sanitize.label(clarification) if clarification else "",
        references=sorted(refs),
        tables=sorted(tables),
        verified_dialect=dialect,
        verified_sql=sql,
    )


def vote(db, uid, sid, mid, pid, *, settings):
    chat = db.scalar(
        select(ChatSession)
        .where(ChatSession.session_id == sid, ChatSession.owner_user_id == uid)
        .with_for_update()
    )
    if not chat or (pid and chat.project_id != pid):
        raise missing()
    pid = chat.project_id
    project, actor = authorize(db, uid, pid, "ask:chat")
    run = db.scalar(
        select(ChatRun).where(
            ChatRun.project_id == pid,
            ChatRun.user_id == uid,
            ChatRun.session_id == sid,
            ChatRun.message_id == mid,
        )
    )
    if not run:
        raise missing()
    old = db.scalar(select(Ticket).where(Ticket.project_id == pid, Ticket.message_id == mid))
    if old:
        if old.status == "removed":
            raise conflict()
        return old
    row = Ticket(
        ticket_id="TKT-" + uuid4().hex,
        project_id=pid,
        message_id=mid,
        voter_id=uid,
        voter=actor.user.username,
        release_id=run.release_id,
        backend=run.backend,
        status="pending",
        created_at=_utc_now(),
        **_snapshot(db, project, run, settings),
    )
    db.add(row)
    return row


def _evolve(db, project, uid, ticket, now, target):
    from semantica_agent.modules.distillation import feedback

    if not ticket.reviewer_id or not ticket.reviewed_at or ticket.removed_at:
        raise conflict()
    pid = project.project_id
    transfer = db.scalar(select(Transfer).filter_by(ticket_id=ticket.ticket_id, kind="evolution"))
    if transfer:
        if transfer.project_id != pid or ticket.evolution_id not in (None, transfer.transfer_id):
            raise conflict()
        ticket.evolution_id = transfer.transfer_id
        if not transfer.feedback_id and transfer.status != "pending":
            raise conflict()
    else:
        if ticket.evolution_id:
            raise conflict()
        ticket.evolution_id = "EV-" + uuid4().hex
        transfer = Transfer(
            transfer_id=ticket.evolution_id,
            ticket_id=ticket.ticket_id,
            project_id=pid,
            kind="evolution",
            status="pending",
            created_by=uid,
            created_at=now,
        )
        db.add(transfer)

    # Reuse the S11 source identity, including transfers already picked up by a legacy scan.
    source = f"ticket:{ticket.message_id}"
    matching = (
        select(feedback.Feedback)
        .join(feedback.Mention)
        .where(
            feedback.Feedback.project_id == pid,
            feedback.Feedback.channel == "conversation",
            feedback.Feedback.release_id == ticket.release_id,
            feedback.Mention.source_ref == source,
        )
    )
    if transfer.feedback_id:
        if db.scalar(matching.where(feedback.Feedback.item_id == transfer.feedback_id)) is None:
            raise conflict()
        return
    row = db.scalar(matching)
    if row is None:
        # A ticket has no free-form reviewer notes. Keep ambiguous targets unassigned.
        targets = {ref.partition("#")[0] for ref in ticket.references if ":" in ref}
        if target and target not in targets:
            raise invalid()
        if not target and len(targets) == 1:
            target = next(iter(targets))
        question = sanitize.question(ticket.question)
        if question != ticket.question:
            raise invalid()
        row, _ = feedback.register(
            db,
            project=project,
            uid=uid,
            channel="conversation",
            ref=source,
            release=ticket.release_id,
            backend=ticket.backend,
            question=question,
            target=target,
            reason="审定工单经转交后仅供检索，需另行核对业务依据。",
            missing=[question[:120]],
            scope_version=source,
        )
        row.details = dict(row.details, source_kind="ticket", source_refs=[ticket.ticket_id])
    transfer.feedback_id = row.item_id


def review(db, uid, pid, key, action, *, target=""):
    project, _ = authorize(db, uid, pid, "eval:manage", lock_iam=action == "evolution")
    row = db.scalar(
        select(Ticket)
        .where(Ticket.project_id == pid, Ticket.ticket_id == key)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if not row:
        raise missing()
    now = _utc_now()
    if action == "remove":
        if row.status == "approved":
            bind_recall(db, pid, row.release_id, row.backend)
            db.execute(delete(Recall).where(Recall.project_id == pid, Recall.ticket_id == key))
        if row.status != "removed":
            row.status = "removed"
            row.removed_at = now
            row.removed_by = uid
    elif row.status == "removed":
        raise conflict()
    elif action == "approve":
        if row.status == "pending":
            if sanitize.question(row.question) != row.question or (
                row.clarification and sanitize.label(row.clarification) != row.clarification
            ):
                raise invalid()
            if project.project_type == "knowledge_only" and (row.tables or row.verified_sql):
                raise invalid()
            bind_recall(db, pid, row.release_id, row.backend)
            db.add(
                Recall(
                    ticket_id=key,
                    project_id=pid,
                    release_id=row.release_id,
                    backend=row.backend,
                    created_at=row.created_at,
                    question=row.question,
                    variant_key=sanitize.variant_key(row.question),
                    clarification=row.clarification,
                    references=sorted(set(row.references + row.tables)),
                    verified_sql=row.verified_sql,
                    verified_dialect=row.verified_dialect,
                )
            )
            row.status = "approved"
            row.reviewer_id = uid
            row.reviewed_at = now
    elif row.status != "approved":
        raise conflict()
    elif action == "evolution":
        _evolve(db, project, uid, row, now, target)
    elif action == "evaluation" and not row.case_id:
        from .cases import promote

        row.case_id = "CASE-" + uuid4().hex
        db.add(
            Transfer(
                transfer_id=row.case_id,
                ticket_id=key,
                project_id=pid,
                kind=action,
                status="pending_review",
                created_by=uid,
                created_at=now,
            )
        )
        promote(db, project, uid, row)
    return row
