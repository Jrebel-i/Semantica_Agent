"""Each frame and its cursor commit together. A terminal commit releases the session slot."""

import asyncio
import json

from fastapi.responses import StreamingResponse
from sqlalchemy import select

from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.evaluation.models import Ticket, TicketReceipt
from semantica_agent.modules.iam.usecases import _as_utc, _utc_now

from .models import ChatEvent, ChatRun, RunEvent, RunItem


def append(db, run, event, **payload):
    transitions = {
        "clarifying": {"plan.proposed", "run.cancelled", "run.failed"},
        "planned": {"plan.proposed", "clarification.resumed", "run.cancelled", "run.failed"},
    }
    if run.status != "running" and event not in transitions.get(run.status, ()):
        raise AppError(status_code=409, code="CHAT_FINISHED", message="本轮已结束")
    if event.startswith("run."):
        run.status = event.split(".")[1]
        run.active_slot = None
        if run.clarification:
            run.clarification = {k: v for k, v in run.clarification.items() if k != "files"}
    elif event == "hitl.clarification":
        run.status = "clarifying"
    elif event == "plan.proposed":
        run.status = "planned"
    elif event == "clarification.resumed":
        run.status = "running"
    if event == "tool.result":
        run.search_done = True
    run.seq += 1
    db.add(
        ChatEvent(
            run_id=run.run_id,
            seq=run.seq,
            event=event,
            payload=dict(
                session_id=run.session_id,
                run_id=run.run_id,
                message_id=run.message_id,
                seq=run.seq,
                **payload,
            ),
        )
    )
    db.flush()


def expire(db, run):
    if run.active_slot and _as_utc(run.expires_at) <= _utc_now():
        append(db, run, "run.failed", code="RUN_INTERRUPTED")


def find(db, sid, rid, *, lock=False, internal=False):
    run = db.get(ChatRun, rid, with_for_update=lock)
    if not run or run.session_id != sid or (run.is_evaluation and not internal):
        raise AppError(status_code=404, code="CHAT_RUN_NOT_FOUND", message="轮次不存在")
    return run


def cancel(db, sid, rid=None):
    run = (
        find(db, sid, rid, lock=True)
        if rid
        else db.scalar(select(ChatRun).where(ChatRun.active_slot == sid).with_for_update())
    )
    if run and run.active_slot:
        append(db, run, "run.cancelled")
        return run.run_id
    return None


def visible_events(db, run, events, cache=None, *, settings, for_share=False):
    from ..builds.policy import baseline
    from ..builds.views import _runtime_blocks, check_scope
    from ..builds.visibility import effective_recall, withdrawals
    from ..projects.models import Project

    if cache is None:
        cache = {}
    from pydantic import ValidationError

    from ..query.summary import public_summary

    for event in events:
        if event.event == "sql.validated":
            event.data = dict(event.data)
            raw = event.data.pop("plan_summary", None)
            if isinstance(raw, dict):
                try:
                    event.data["plan_summary"] = public_summary(raw)
                except ValidationError:
                    event.data["ready_to_execute"] = False
            else:
                event.data["ready_to_execute"] = False
        citations = event.data.get("citations")
        if not citations:
            continue
        key = (run.project_id, run.release_id)
        if key not in cache:
            try:
                view = baseline(db, *key)
                project = db.get(Project, run.project_id)
                if view["b_version"]:
                    check_scope(db, settings, run.project_id, view)
                online = effective_recall(db, view, run.release_id)
                blocked = _runtime_blocks(db, settings, project, view, online_recall=online)
                cache[key] = (
                    set(blocked) | set(view["quarantine"]),
                    withdrawals(db, run.project_id, view["documents"])
                    if view["policy"]["project_type"] == "warehouse"
                    else {},
                    view["quarantine"],
                    set(blocked),
                )
            except (AppError, KeyError, ValueError):
                cache[key] = None
        allowed = cache[key]
        visible = []
        for citation in citations:
            if not allowed or citation.get("doc_id") in allowed[1]:
                continue
            blocked = allowed[0]
            if for_share and citation.get("ref") in allowed[3]:
                continue
            if citation.get("ref") in blocked and not (
                "source_path" in citation and citation["source_path"] is None
            ):
                continue
            row = dict(citation)
            row.pop("share_redacted", None)
            row.pop("share_detail_refs", None)
            if for_share and row.get("ref") in allowed[2]:
                row["quarantine_reasons"] = allowed[2][row["ref"]]
            dependencies = row.pop("detail_refs", None)
            if for_share and row.get("zone") == "C":
                row["share_detail_refs"] = sorted(set(dependencies or ()) - blocked)
            if (
                row.get("zone") == "C"
                and blocked
                and (dependencies is None or not blocked.isdisjoint(dependencies))
            ):
                # Older serialized views cannot prove independence from revoked targets.
                if for_share:
                    row["share_redacted"] = True
                row.pop("detail", None)
                if row.get("source_path"):
                    row["excerpt"] = row["ref"]
            visible.append(row)
        event.data = dict(event.data, citations=visible)
        if len(visible) != len(citations):
            event.data = dict(
                event.data,
                citations=visible,
                citations_hidden=True,
                summary=f"当前可见 {len(visible)} 条证据",
            )
            event.data.pop("ranked_refs", None)
    return events


def frames(db, run, after, *, settings):
    rows = db.scalars(
        select(ChatEvent)
        .where(ChatEvent.run_id == run.run_id, ChatEvent.seq > after, ChatEvent.seq <= run.seq)
        .order_by(ChatEvent.seq)
    )
    return visible_events(
        db, run, [RunEvent(event=e.event, data=e.payload) for e in rows], settings=settings
    )


def item(db, run, events=None, *, settings):
    return RunItem(
        resolved_clarification=run.resolved_clarification,
        is_evaluation=run.is_evaluation,
        client_request_id=run.client_request_id,
        run_id=run.run_id,
        message_id=run.message_id,
        content=run.content,
        status=run.status,
        events=frames(db, run, 0, settings=settings) if events is None else events,
    )


def history(db, sid, *, settings):
    active = db.scalar(
        select(ChatRun)
        .where(ChatRun.active_slot == sid, ChatRun.expires_at <= _utc_now())
        .with_for_update()
    )
    if active:
        expire(db, active)
    runs = db.scalars(
        select(ChatRun)
        .where(ChatRun.session_id == sid, ChatRun.is_evaluation.is_(False))
        .order_by(ChatRun.created_at, ChatRun.run_id)
    ).all()
    if not runs:
        return []
    cursors = {run.run_id: run.seq for run in runs}
    grouped = {rid: [] for rid in cursors}
    for e in db.scalars(
        select(ChatEvent)
        .join(ChatRun)
        .where(ChatRun.session_id == sid, ChatRun.is_evaluation.is_(False))
        .order_by(ChatEvent.run_id, ChatEvent.seq)
    ):
        if e.seq <= cursors.get(e.run_id, 0):
            grouped[e.run_id].append(RunEvent(event=e.event, data=e.payload))
    receipts = {
        t.message_id: TicketReceipt.model_validate(t)
        for t in db.scalars(
            select(Ticket)
            .join(ChatRun, ChatRun.message_id == Ticket.message_id)
            .where(
                ChatRun.session_id == sid,
                ChatRun.is_evaluation.is_(False),
                Ticket.project_id == ChatRun.project_id,
                Ticket.voter_id == ChatRun.user_id,
            )
        )
    }
    cache = {}
    result = [
        item(
            db,
            r,
            visible_events(db, r, grouped[r.run_id], cache, settings=settings),
            settings=settings,
        )
        for r in runs
    ]
    for row in result:
        row.ticket = receipts.get(row.message_id)
    return result


def subscribe(request, sid, rid, pid, after, authorize):
    factory = create_session_factory(request.app.state.engine)

    def read(cursor):
        with factory.begin() as db:
            authorize(db, request, sid, pid)
            run = find(db, sid, rid, lock=True)
            expire(db, run)
            if cursor > run.seq:
                raise AppError(status_code=409, code="CHAT_CURSOR_INVALID", message="请刷新会话")
            return (
                frames(db, run, cursor, settings=request.app.state.settings),
                run.status,
                run.message_id,
            )

    initial = read(after)

    async def stream():
        cursor = after
        batch, status, _ = initial
        while True:
            for frame in batch:
                cursor = frame.data["seq"]
                data = json.dumps(frame.data, ensure_ascii=False)
                yield f"event: {frame.event}\ndata: {data}\n\n"
            if status != "running":
                if status in ("failed", "cancelled"):
                    request.state.observation.failed = True
                return
            await asyncio.sleep(0.15)
            if await request.is_disconnected():
                request.state.observation.failed = True
                return
            try:
                batch, status, _ = await asyncio.to_thread(read, cursor)
            except AppError:
                request.state.observation.failed = True
                return

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={
            "X-Chat-Run-Id": rid,
            "X-Chat-Message-Id": initial[2],
            "Cache-Control": "no-store",
            "X-Accel-Buffering": "no",
        },
    )
