"""Each frame and its cursor commit together. A terminal commit releases the session slot."""

import asyncio
import json
from contextlib import suppress
from time import monotonic
from typing import NamedTuple

from fastapi.responses import StreamingResponse
from sqlalchemy import and_, or_, select
from sqlalchemy.orm import defer, load_only

from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.evaluation.models import Ticket, TicketReceipt
from semantica_agent.modules.iam.usecases import _as_utc, _utc_now

from .models import ChatEvent, ChatRun, RunEvent, RunItem

# A paused run can carry encrypted attachments. Expiry still reads and removes
# them under the same row lock, but cursors and idempotency checks need no body.
WITHOUT_CLARIFICATION = (defer(ChatRun.clarification),)
_POLL_FIELDS = (
    load_only(
        ChatRun.session_id,
        ChatRun.is_evaluation,
        ChatRun.active_slot,
        ChatRun.expires_at,
        ChatRun.seq,
        ChatRun.status,
        ChatRun.message_id,
        ChatRun.project_id,
        ChatRun.release_id,
    ),
)


def append(db, run, event, **payload):
    transitions = {
        "clarifying": {"plan.proposed", "run.cancelled", "run.failed"},
        "planned": {"plan.proposed", "clarification.resumed", "run.cancelled", "run.failed"},
    }
    if run.status != "running" and event not in transitions.get(run.status, ()):
        raise AppError.conflict("CHAT_FINISHED", "本轮已结束")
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
    if event.startswith("run."):
        from ..distillation.interaction_traces import finish_web_trace

        finish_web_trace(db, run)


def _expired(run):
    return run.active_slot and _as_utc(run.expires_at) <= _utc_now()


def expire(db, run):
    if _expired(run):
        append(db, run, "run.failed", code="RUN_INTERRUPTED")


def find(db, sid, rid, *, lock=False, internal=False, options=()):
    run = db.get(ChatRun, rid, with_for_update=lock, options=options)
    if not run or run.session_id != sid or (run.is_evaluation and not internal):
        raise AppError.not_found("CHAT_RUN_NOT_FOUND", "轮次不存在")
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


def _visible_metadata(context, blocked):
    tables = []
    for table in context["tables"]:
        if f"table:{table['table_fqn']}" in blocked:
            continue
        if table.get("lineage"):
            edges = [
                edge
                for edge in table["lineage"]
                if f"table:{edge['source_table_fqn']}" not in blocked
                and f"table:{edge['target_table_fqn']}" not in blocked
            ]
            table = dict(table, lineage=edges)
        tables.append(table)
    return dict(context, tables=tables)


_REDACTED_PROPOSAL = "原选择口径已撤回或受限，不展示详情。"
# Only fixed, source-independent notices can survive projection without
# carrying an uncited metric, table or column from legacy retrieval text.
_RETRIEVAL_NOTICES = (
    "仅展示有限候选。未命中或来源关闭不能证明知识不存在。",
    "A 区已冻结，在线问答不读取历史文档或相似工单。",
    "A 区在线召回已关闭，仅能核对已获准的历史锚点。",
    "工单仅供参考，不能替代知识证据或作为可执行 SQL。",
    "精读剩余预算不足，请分段读取",
)


class _Visibility(NamedTuple):
    blocked: set
    withdrawn: set
    quarantine: dict
    restricted: set
    withdrawn_paths: set
    a_frozen: bool


def document_option(option):
    ref = option.get("evidence_ref") or ""
    return option.get("zone") == "A" or (
        not ref.startswith(("concept:", "metric:", "segment:", "binding:", "knowledge:"))
        and ("#" in ref or ref.startswith("quick_base/"))
    )


def document_answer(db, run, events=None):
    card = getattr(run, "clarification", None) or {}
    if any(
        isinstance(opt, dict) and opt.get("key") == card.get("selected") and document_option(opt)
        for opt in card.get("options") or ()
    ):
        return True
    if not events or events[0].data.get("seq", 1) > 1:
        # Stored shares and late cursors need the original, unfiltered provenance.
        results = db.scalars(
            select(ChatEvent.payload).filter_by(run_id=run.run_id, event="tool.result")
        )
    else:
        results = (e.data for e in events if e.event == "tool.result")
    return any(c.get("zone") == "A" for data in results for c in data.get("citations") or ())


def visible_events(db, run, events, cache=None, *, settings, for_share=False):
    if not events:
        return events

    from ..builds.policy import baseline
    from ..builds.release_projection import project_release
    from ..builds.views import check_scope, live_source_restrictions
    from ..builds.visibility import online_policy

    if cache is None:
        cache = {}
    from pydantic import ValidationError

    from ..query.summary import public_summary

    _REDACTED_NOTICE = "当前发布存在物理映射或授权范围限制，仅提供解释，禁止生成 SQL。"
    card_options = {
        opt["key"]: opt
        for opt in ((getattr(run, "clarification", None) or {}).get("options") or ())
        if isinstance(opt, dict) and "key" in opt
    }

    def _option_restricted(key, evidence_ref, release):
        blocked = release.blocked
        withdrawn_paths = release.withdrawn_paths
        if key in blocked or evidence_ref in blocked:
            return True
        if isinstance(evidence_ref, str) and evidence_ref.partition("#")[0] in withdrawn_paths:
            return True
        stored = card_options.get(key) or {}
        if release.a_frozen and (document_option(stored) or not (stored or evidence_ref)):
            return True
        stored_ev = stored.get("evidence_ref")
        if stored_ev in blocked or (
            isinstance(stored_ev, str) and stored_ev.partition("#")[0] in withdrawn_paths
        ):
            return True
        return any(ref in blocked for ref in (stored.get("selected_refs") or ()))

    def _load_allowed():
        key = (run.project_id, run.release_id)
        if key not in cache:
            try:
                view = project_release(baseline(db, *key))
                if view["b_version"]:
                    check_scope(db, settings, run.project_id, view)
                online, frozen = online_policy(db, view, run.release_id)
                docs, blocked = live_source_restrictions(
                    db,
                    run.project_id,
                    view,
                    online_recall=online,
                    actor_user_id=getattr(run, "user_id", None),
                    permission="ask:chat",
                )
                warehouse_docs = docs if view["policy"]["project_type"] == "warehouse" else {}
                withdrawn_paths = {
                    view["documents"][doc_id]["file_path"]
                    for doc_id in warehouse_docs
                    if doc_id in view.get("documents", {})
                }
                cache[key] = _Visibility(
                    set(blocked) | set(view["quarantine"]),
                    set(warehouse_docs),
                    view["quarantine"],
                    set(blocked),
                    withdrawn_paths,
                    frozen,
                )
            except (AppError, KeyError, ValueError):
                cache[key] = None
        return cache[key]

    raw_deltas = [e for e in events if e.event == "message.delta" and not e.data.get("_notice")]
    if raw_deltas:
        release = _load_allowed()
        hide_answer = release is None or (release.a_frozen and document_answer(db, run, events))
        for event in raw_deltas:
            # Legacy SQL failures did not record their dependencies. A late cursor
            # must apply the same conservative policy even without citation frames.
            if (event.data.get("delta") or "").startswith("取数已阻断 · ") and (
                hide_answer or release.blocked or release.withdrawn
            ):
                event.data = dict(event.data, delta=_REDACTED_NOTICE + "\n")
            elif hide_answer:
                event.data = dict(event.data, delta="")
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
        if event.event == "tool.result" and "summary" in event.data and "citations" in event.data:
            original = event.data["summary"] or ""
            notices = " ".join(text for text in _RETRIEVAL_NOTICES if text in original)
            event.data = dict(event.data, summary=f"命中 {len(citations or ())} 条证据。{notices}")
        needs_check = bool(
            citations
            or "metadata_context" in event.data
            or "execution_notice" in event.data
            or "_notice" in event.data
            or event.event in {"hitl.clarification", "plan.proposed"}
        )
        if not needs_check:
            continue
        allowed = _load_allowed()
        if event.event == "hitl.clarification" and isinstance(event.data.get("options"), list):
            event.data = dict(event.data)
            redacted_options = []
            for opt in event.data["options"]:
                if not isinstance(opt, dict):
                    redacted_options.append(opt)
                    continue
                if (
                    allowed
                    and allowed.a_frozen
                    and (
                        document_option(opt)
                        or document_option(card_options.get(opt.get("key"), {}))
                    )
                ):
                    event.data["question"] = "原候选依据当前不可见。"
                    continue
                if not allowed or _option_restricted(
                    opt.get("key"), opt.get("evidence_ref"), allowed
                ):
                    row = {
                        k: v
                        for k, v in opt.items()
                        if k not in {"title", "description", "evidence_ref", "badge"}
                    }
                    row.update(
                        title="原候选口径已撤回或受限",
                        description="该候选依据当前不可见。",
                        evidence_ref="",
                    )
                    redacted_options.append(row)
                else:
                    redacted_options.append(opt)
            event.data["options"] = redacted_options
        if event.event == "plan.proposed":
            opt_key = event.data.get("selected_option_key")
            if not allowed or _option_restricted(opt_key, None, allowed):
                event.data = dict(
                    event.data,
                    summary=_REDACTED_PROPOSAL,
                    can_generate_sql=False,
                )
                if not allowed or allowed.a_frozen:
                    event.data.pop("selected_option_key", None)
        if "_notice" in event.data or "execution_notice" in event.data:
            event.data = dict(event.data)
            is_delta = event.data.pop("_notice", False)
            notice_tables = event.data.pop("_notice_tables", None) or ()
            notice_refs = event.data.pop("_notice_refs", None) or ()
            field = "delta" if is_delta else "execution_notice"
            text = event.data.get(field) or ""
            blocked_tables = (
                {r.removeprefix("table:") for r in allowed.blocked if r.startswith("table:")}
                if allowed
                else set()
            )
            if (
                not allowed
                or (for_share and allowed.restricted)
                or not allowed.blocked.isdisjoint(notice_refs)
                or not blocked_tables.isdisjoint(notice_tables)
                or any(fqn and fqn in text for fqn in blocked_tables)
            ):
                event.data[field] = _REDACTED_NOTICE + ("\n" if is_delta else "")
        if "metadata_context" in event.data:
            event.data = dict(event.data)
            context = event.data.pop("metadata_context")
            if allowed and context:
                event.data["metadata_context"] = _visible_metadata(context, allowed.blocked)
        if not citations:
            continue
        visible = []
        for citation in citations:
            if not allowed or citation.get("doc_id") in allowed.withdrawn:
                continue
            if allowed.a_frozen and citation.get("zone") == "A":
                continue
            blocked = allowed.blocked
            if citation.get("zone") == "B" and f"table:{citation['ref']}" in blocked:
                continue
            if citation.get("ref") in allowed.restricted:
                continue
            if citation.get("ref") in blocked and not (
                "source_path" in citation and citation["source_path"] is None
            ):
                continue
            row = dict(citation)
            row.pop("share_redacted", None)
            row.pop("share_detail_refs", None)
            if for_share and row.get("ref") in allowed.quarantine:
                row["quarantine_reasons"] = allowed.quarantine[row["ref"]]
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
            event.data.update(citations_hidden=True, summary=f"当前可见 {len(visible)} 条证据")
            event.data.pop("ranked_refs", None)
    return events


def stored_events(db, run, after=None):
    if after is not None and after >= run.seq:
        return []
    query = (
        select(ChatEvent.event, ChatEvent.payload)
        .where(ChatEvent.run_id == run.run_id, ChatEvent.seq <= run.seq)
        .order_by(ChatEvent.seq)
    )
    if after is not None:
        query = query.where(ChatEvent.seq > after)
    return [RunEvent(event=event, data=data) for event, data in db.execute(query)]


def frames(db, run, after, *, settings):
    return visible_events(db, run, stored_events(db, run, after), settings=settings)


def item(db, run, events=None, *, settings):
    if events is None:
        events = frames(db, run, 0, settings=settings)
    completed = events[-1].data if events and events[-1].event == "run.completed" else {}
    resolved = run.resolved_clarification
    proposals = [e for e in events if e.event == "plan.proposed"]
    if resolved and proposals and proposals[-1].data.get("summary") == _REDACTED_PROPOSAL:
        resolved = "原选择口径已撤回或受限"
    return RunItem(
        answer_mode=completed.get("answer_mode"),
        metadata_context=completed.get("metadata_context"),
        mapping_unavailable=completed.get("mapping_unavailable"),
        execution_notice=completed.get("execution_notice"),
        execution_restricted=completed.get("execution_restricted"),
        resolved_clarification=resolved,
        is_evaluation=run.is_evaluation,
        client_request_id=run.client_request_id,
        run_id=run.run_id,
        message_id=run.message_id,
        content=run.content,
        status=run.status,
        events=events,
    )


DEFAULT_RUN_LIMIT = 50
DEFAULT_EVENT_LIMIT = 500
MAX_SINGLE_RUN_EVENTS = 2000
_TERMINAL_EVENTS = {
    "completed": "run.completed",
    "failed": "run.failed",
    "cancelled": "run.cancelled",
}


def history_bounded(
    db,
    sid,
    *,
    settings,
    run_limit: int = DEFAULT_RUN_LIMIT,
    event_limit: int = DEFAULT_EVENT_LIMIT,
):
    """Load up to the most recent run_limit runs and event_limit events in chronological order."""
    if run_limit < 1 or event_limit < 1:
        raise ValueError("run_limit and event_limit must be positive")
    active = db.scalar(
        select(ChatRun)
        .where(ChatRun.active_slot == sid, ChatRun.expires_at <= _utc_now())
        .with_for_update()
    )
    if active:
        expire(db, active)
    # A receipt is unique by project and message. Keep the voter condition in the
    # join so missing or foreign tickets cannot remove a run from its history.
    raw_rows = db.execute(
        select(
            ChatRun.run_id,
            ChatRun.message_id,
            ChatRun.project_id,
            ChatRun.user_id,
            ChatRun.release_id,
            ChatRun.seq,
            ChatRun.content,
            ChatRun.client_request_id,
            ChatRun.status,
            ChatRun.clarification,
            ChatRun.resolved_clarification,
            ChatRun.is_evaluation,
            Ticket.ticket_id,
            Ticket.status.label("ticket_status"),
        )
        .outerjoin(
            Ticket,
            (Ticket.message_id == ChatRun.message_id)
            & (Ticket.project_id == ChatRun.project_id)
            & (Ticket.voter_id == ChatRun.user_id),
        )
        .where(ChatRun.session_id == sid, ChatRun.is_evaluation.is_(False))
        .order_by(ChatRun.created_at.desc(), ChatRun.run_id.desc())
        .limit(run_limit + 1)
    ).all()
    runs_truncated = len(raw_rows) > run_limit
    selected_newest_first = raw_rows[:run_limit]
    if not selected_newest_first:
        return [], False, False
    captured_seq = {row.run_id: max(row.seq, 0) for row in selected_newest_first}
    kept_newest_first = []
    used_events = 0
    events_truncated = False
    for row in selected_newest_first:
        run_seq = captured_seq[row.run_id]
        if used_events + run_seq > event_limit:
            events_truncated = True
            runs_truncated = True
            break
        used_events += run_seq
        kept_newest_first.append(row)
    if not kept_newest_first:
        newest = selected_newest_first[0]
        newest_seq = captured_seq[newest.run_id]
        if newest_seq > max(event_limit, MAX_SINGLE_RUN_EVENTS):
            raise AppError.conflict(
                "CHAT_HISTORY_TOO_LARGE",
                "最新轮次事件过多，请单独刷新或新建会话",
            )
        kept_newest_first = [newest]
        has_older = len(selected_newest_first) > 1 or len(raw_rows) > run_limit
        runs_truncated = has_older
        events_truncated = has_older
    runs = {row.run_id: row for row in reversed(kept_newest_first)}
    fetch_limit = max(event_limit, sum(captured_seq[rid] for rid in runs))
    event_filters = or_(
        *[
            and_(
                ChatEvent.run_id == rid,
                ChatEvent.seq >= 1,
                ChatEvent.seq <= captured_seq[rid],
            )
            for rid in runs
        ]
    )
    raw_events = db.execute(
        select(ChatEvent.run_id, ChatEvent.seq, ChatEvent.event, ChatEvent.payload)
        .where(event_filters)
        .order_by(ChatEvent.run_id, ChatEvent.seq)
        .limit(fetch_limit + 1)
    ).all()
    if len(raw_events) > fetch_limit:
        events_truncated = True
    grouped_seqs = {rid: [] for rid in runs}
    grouped = {rid: [] for rid in runs}
    for rid, seq, event, data in raw_events[:fetch_limit]:
        grouped_seqs[rid].append(seq)
        grouped[rid].append(RunEvent(event=event, data=data))
    for rid, run in runs.items():
        if grouped_seqs[rid] != list(range(1, captured_seq[rid] + 1)):
            raise AppError.conflict("CHAT_HISTORY_INCOMPLETE", "历史记录不完整，请刷新会话")
        if expected_tail := _TERMINAL_EVENTS.get(run.status):
            if not grouped[rid] or grouped[rid][-1].event != expected_tail:
                raise AppError.conflict("CHAT_HISTORY_INCOMPLETE", "历史记录不完整，请刷新会话")
    cache = {}
    result = []
    for run in runs.values():
        events = visible_events(db, run, grouped[run.run_id], cache, settings=settings)
        row = item(db, run, events, settings=settings)
        if run.ticket_id is not None:
            row.ticket = TicketReceipt(ticket_id=run.ticket_id, status=run.ticket_status)
        result.append(row)
    return result, runs_truncated, events_truncated


def history(
    db,
    sid,
    *,
    settings,
    run_limit: int = DEFAULT_RUN_LIMIT,
    event_limit: int = DEFAULT_EVENT_LIMIT,
):
    runs, _, _ = history_bounded(
        db,
        sid,
        settings=settings,
        run_limit=run_limit,
        event_limit=event_limit,
    )
    return runs


def subscribe(request, sid, rid, pid, after, authorize, *, heartbeat_seconds=15):
    factory = create_session_factory(request.app.state.engine)

    def read(cursor):
        with factory.begin() as db:
            authorize(db, request, sid, pid)
            run = find(db, sid, rid, options=_POLL_FIELDS)
            if _expired(run):
                # A locking get alone can reuse stale fields from the identity map.
                db.expunge(run)
                run = find(db, sid, rid, lock=True)
                expire(db, run)
            if cursor > run.seq:
                raise AppError.conflict("CHAT_CURSOR_INVALID", "请刷新会话")
            return (
                frames(db, run, cursor, settings=request.app.state.settings),
                run.status,
                run.message_id,
            )

    initial = read(after)

    async def stream():
        cursor = after
        batch, status, _ = initial
        last_sent = monotonic()
        completion = getattr(request.state, "chat_completion", None)
        if completion:
            # Register first, then check for a worker that finished before subscription.
            # This only shortens the wait. Every read still reauthorizes against the journal.
            loop = asyncio.get_running_loop()
            done = asyncio.Event()
            completion.wake = lambda: loop.call_soon_threadsafe(done.set)
            if completion.finished:
                done.set()
        while True:
            for frame in batch:
                cursor = frame.data["seq"]
                data = json.dumps(frame.data, ensure_ascii=False)
                last_sent = monotonic()
                yield f"event: {frame.event}\ndata: {data}\n\n"
            if status != "running":
                if status in ("failed", "cancelled"):
                    request.state.observation.failed = True
                return
            if completion:
                with suppress(TimeoutError):
                    await asyncio.wait_for(done.wait(), 0.15)
                    completion = None
            else:
                await asyncio.sleep(0.15)
            if await request.is_disconnected():
                request.state.observation.failed = True
                return
            try:
                batch, status, _ = await asyncio.to_thread(read, cursor)
                if (
                    not batch
                    and status == "running"
                    and monotonic() - last_sent >= heartbeat_seconds
                ):
                    last_sent = monotonic()
                    yield ": ping\n\n"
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
