"""Capture S10 question and selected evidence, never replay a user's answer or credentials."""

import re
from uuid import uuid4

from sqlalchemy import delete, select, update

from semantica_agent.core.errors import AppError
from semantica_agent.modules.chat.models import ChatRun, ChatSession
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.usecases import _utc_now, resolve_job_actor
from semantica_agent.modules.projects.models import Project

from . import sanitize
from .models import Recall, Ticket, Transfer, bind_recall


def missing():
    return AppError(status_code=404, code="TICKET_NOT_FOUND", message="工单或消息不存在")


def conflict():
    return AppError(status_code=409, code="TICKET_CONFLICT", message="工单状态已变化，请刷新后重试")


def invalid():
    return AppError(
        status_code=422, code="TICKET_NOT_ELIGIBLE", message="仅可收录已完成且口径明确的真实问答"
    )


def authorize(db, uid, pid, permission, *, write=True):
    if write and db.get_bind().dialect.name == "sqlite":
        db.execute(update(Project).where(Project.project_id == pid).values(status=Project.status))
    project = db.get(Project, pid, with_for_update=write)
    actor = resolve_job_actor(db, user_id=uid, job_id="ticket")
    require_permission(actor, permission, project_id=pid)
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


def review(db, uid, pid, key, action):
    project, actor = authorize(db, uid, pid, "eval:manage")
    if action == "evolution":
        require_permission(actor, "distill:manage", project_id=pid)
    row = db.scalar(
        select(Ticket).where(Ticket.project_id == pid, Ticket.ticket_id == key).with_for_update()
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
    else:
        if row.status != "approved":
            raise conflict()
        field = {"evaluation": "case_id", "evolution": "evolution_id"}[action]
        if not getattr(row, field):
            ref = ("CASE-" if action == "evaluation" else "EV-") + uuid4().hex
            db.add(
                Transfer(
                    transfer_id=ref,
                    ticket_id=key,
                    project_id=pid,
                    kind=action,
                    status="pending_review" if action == "evaluation" else "pending",
                    created_by=uid,
                    created_at=now,
                )
            )
            setattr(row, field, ref)
            if action == "evaluation":
                from .cases import promote

                promote(db, project, uid, row)
    return row
