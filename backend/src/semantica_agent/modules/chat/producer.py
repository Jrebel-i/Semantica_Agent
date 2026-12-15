"""Drive the isolated runner independently of the HTTP subscriber."""

import re
import time
from contextlib import closing, nullcontext, suppress
from types import SimpleNamespace
from uuid import uuid4

from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.iam.usecases import _as_utc, _utc_now
from semantica_agent.modules.mcp import evidence
from semantica_agent.modules.query.plans import evaluate, message_plan, require_active

from . import choices, clarifications, grants
from .journal import append, find
from .models import ChatRun, ChatSession

MAPPING_UNAVAILABLE = "EVAL_MAPPING_UNAVAILABLE"
JOIN_FANOUT = "EVAL_JOIN_FANOUT"


def citations(state, ctx, data):
    anchors = {
        (e["doc_id"], e["line_range"]): e["version_id"]
        for e in ctx.evidence.values()
        if e["zone"] == "A"
    }
    for chunk in data["a_zone_chunks"]:
        start, end = chunk["line_range"].replace("L", "").split("-")
        detail = evidence.read(
            state,
            ctx,
            dict(
                zone="A",
                path=chunk["file_path"],
                anchor=chunk["anchor"],
                start_line=int(start),
                end_line=int(end),
            ),
        )
        yield dict(
            detail=detail[:8192],
            zone="A",
            ref=chunk["file_path"] + "#" + chunk["line_range"],
            excerpt=chunk["snippet"],
            anchor=chunk["anchor"],
            doc_id=chunk["doc_id"],
            version_id=anchors[chunk["doc_id"], chunk["line_range"]],
        )
    for hit in data["c_zone_hits"]:
        yield dict(
            detail=hit["display_name"] + " · " + hit["entity_kind"] + " · " + hit["entity_ref"],
            zone="C",
            ref=hit["entity_ref"],
            excerpt=hit["description"],
            source=hit["yaml_file"],
        )
    for table in data["b_zone_tables"]:
        yield dict(
            zone="B",
            ref=table["table_fqn"],
            excerpt=table["grain"] or table["table_fqn"],
            detail="分区字段 " + ("、".join(table["partition_columns"]) or "无"),
        )


def cancel_runtime(state, rid):
    if rid:
        with suppress(Exception):
            state.chat_sandbox.cancel(rid)


def produce(state, req, kind, trace=None):
    if trace:
        trace.bind("web", req.session_id)
    factory = create_session_factory(state.engine)

    def authorized(db):
        run = find(db, req.session_id, req.run_id, lock=True, internal=True)
        grants.verify(db, req.mcp_token, "mcp", req.project_id, req.run_id)
        return run

    def emit(event, **fields):
        with factory.begin() as db:
            append(db, authorized(db), event, **fields)

    error = "RUN_INTERRUPTED"
    try:
        with factory.begin() as db:
            run = authorized(db)
            is_evaluation = run.is_evaluation
            card = run.clarification
            shared_summary = db.get(ChatSession, req.session_id).shared_summary
        with closing(state.chat_sandbox.stream(req)) as stream:
            if next(stream)["type"] != "ready":
                raise ValueError
            if not card:
                emit(
                    "session.ready",
                    pod_status="ready",
                    release_id=req.release_id,
                    backend=req.backend,
                    attachments=[
                        {
                            k: item[k]
                            for k in ("attachment_id", "filename", "media_type", "size_bytes")
                        }
                        for item in req.attachments
                    ],
                    skills=[
                        {k: item[k] for k in ("skill_id", "name", "version")} for item in req.skills
                    ],
                )
            if next(stream)["type"] != "search":
                raise ValueError
            call = dict(tool="search_knowledge", call_id=uuid4().hex)
            emit("tool.call", args={"query": req.question}, **call)
            error = "RETRIEVAL_FAILED"
            started = time.monotonic()
            ctx = SimpleNamespace(
                is_evaluation=is_evaluation,
                project_id=req.project_id,
                user_id=req.user_id,
                backend=req.backend,
                release_id=req.release_id,
                evidence={},
            )
            with trace.tool("search_knowledge") if trace else nullcontext():
                result, notice = evidence.search(
                    state, SimpleNamespace(project_type=kind), ctx, dict(query=req.question)
                )
                decision = choices.assess(state, ctx, result, kind, req.question)
                refs = [
                    dict(c, id=f"resume-{n}" if card else f"cite-{n}", release_id=req.release_id)
                    for n, c in enumerate(citations(state, ctx, result), 1)
                ]
            emit(
                "tool.result",
                elapsed_ms=int((time.monotonic() - started) * 1000),
                summary=f"命中 {len(refs)} 条证据。{notice}",
                citations=refs,
                **({"ranked_refs": ctx.ranked_refs} if is_evaluation else {}),
                **call,
            )
            if (
                not refs
                or decision.reason
                or (result["ambiguity_candidates"] and not decision.options)
            ):
                if is_evaluation:
                    # A missing source or ambiguous question is not a verified mapping refusal.
                    if (
                        kind == "warehouse"
                        and decision.reason
                        and (
                            decision.reason
                            in (
                                "当前数据集缺少唯一有效的口径绑定，不能生成 SQL。",
                                "缺少可验证的口径绑定。",
                            )
                            or decision.reason.endswith("已隔离，不能生成 SQL。")
                        )
                    ):
                        emit("run.failed", code=MAPPING_UNAVAILABLE)
                        return
                    error = "EVIDENCE_INSUFFICIENT"
                    raise ValueError
                stream.close()
                from semantica_agent.modules.distillation.feedback import project_lock

                with trace.tool("report_knowledge_gap") if trace else nullcontext():
                    with factory.begin() as db:
                        project = project_lock(db, req.project_id, req.user_id, "ask:chat")
                        clarifications.report_gap(
                            db,
                            authorized(db),
                            project,
                            decision.reason or "当前发布中缺少足够的可核验证据，已停止生成 SQL。",
                        )
                return
            if decision.options and not card:
                stream.close()
                with factory.begin() as db:
                    clarifications.pause(
                        db, authorized(db), decision, refs, req.attachments, state.settings
                    )
                return
            clarifications.scope_answer(result, decision, card)
            error = "RUN_INTERRUPTED"
            context = dict(result, notice=notice)
            if shared_summary:
                context["shared_summary"] = shared_summary
            frame = stream.send(context)
            pending = ""
            length = 0
            has_plan = False
            while True:
                if frame["type"] == "text":
                    text = frame["text"]
                    length += len(text)
                    if not isinstance(text, str) or length > 65536:
                        raise ValueError
                    pending += text
                    # Hold trailing Latin tokens across chunks, including a split SELECT.
                    if re.search(
                        r"(?i)(?<![a-z0-9_])(?:select|with|insert|update|delete|drop|alter|create|merge|truncate)(?![a-z0-9_])|```",
                        pending,
                    ):
                        raise ValueError
                    suffix = re.search(r"[a-zA-Z0-9_`]+$", pending)
                    end = suffix.start() if suffix else len(pending)
                    if end:
                        emit("message.delta", delta=pending[:end])
                        pending = pending[end:]
                elif (
                    frame["type"] == "sql"
                    and kind == "warehouse"
                    and decision.can_generate_sql
                    and not has_plan
                ):
                    with factory() as db:
                        run = authorized(db)
                        dialect = run.dialect
                        plan = message_plan(
                            db.get(ChatSession, req.session_id),
                            run.message_id,
                            req.release_id,
                            decision.selected_refs
                            if decision.selected_refs is not None
                            else {
                                h["entity_ref"]
                                for h in result["c_zone_hits"]
                                if h["yaml_file"]
                                and h["entity_ref"].startswith(("metric:", "segment:", "binding:"))
                            },
                        )
                    with trace.tool("validate_sql") if trace else nullcontext():
                        checked = evaluate(state, plan, frame["sql"], dialect)
                        if not checked["valid"]:
                            # Only credit a specific S09 rejection, never a generic parser
                            # failure, missing JOIN proof or an earlier partial answer.
                            if (
                                is_evaluation
                                and not length
                                and checked["errors"]
                                in (
                                    ["fanout_grain_check · 右侧度量可能重复，请按公共键预聚合"],
                                    ["fanout_grain_check · 跨事实表请在两端先按完整公共键聚合"],
                                )
                            ):
                                emit("run.failed", code=JOIN_FANOUT)
                                return
                            raise ValueError
                    with factory.begin() as db:
                        run = authorized(db)
                        require_active(db, plan)
                        db.add(plan)
                        append(
                            db,
                            run,
                            "sql.validated",
                            sql=checked["normalized_sql"],
                            verification_refs=sorted(
                                set(plan.selected_refs + plan.validation["refs"])
                            ),
                            checks=checked["checks"],
                            dialect=dialect,
                            ready_to_execute=True,
                            plan_summary=checked["plan_summary"],
                        )
                    has_plan = True
                elif frame["type"] == "completed" and (length or has_plan):
                    if pending:
                        emit("message.delta", delta=pending)
                    with factory.begin() as db:
                        run = authorized(db)
                        if card:
                            run.resolved_clarification = clarifications.selected(card)["title"]
                        append(db, run, "run.completed")
                    return
                else:
                    raise ValueError
                frame = next(stream)
    except Exception as exc:
        with factory.begin() as db:
            run = db.get(ChatRun, req.run_id, with_for_update=True)
            if run and run.status == "running":
                if _as_utc(run.expires_at) <= _utc_now():
                    error = "RUN_INTERRUPTED"
                elif isinstance(exc, AppError) and exc.status_code in (401, 403):
                    error = "ACCESS_REVOKED"
                append(db, run, "run.failed", code=error)
        # Closing the runner iterator owns cleanup, even after a failed create.
