"""Drive the isolated runner independently of the HTTP subscriber."""

import re
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import contextmanager, nullcontext, suppress
from string import ascii_letters, digits
from threading import Thread
from types import SimpleNamespace
from uuid import uuid4

from sqlalchemy import select

from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.iam.usecases import _as_utc, _utc_now
from semantica_agent.modules.mcp import evidence
from semantica_agent.modules.query.plans import (
    evaluate,
    message_plan,
    referenced_tables,
    require_active,
)
from semantica_agent.modules.query.targets import UNKNOWN, physical_scope

from . import choices, clarifications, grants, grounding, share_preview, shares
from .attachments import turn_metadata
from .journal import append, document_option, find
from .models import ChatRun, ChatSession

MAPPING_UNAVAILABLE = "EVAL_MAPPING_UNAVAILABLE"
JOIN_FANOUT = "EVAL_JOIN_FANOUT"

_SQL = "select with insert update delete drop alter create merge truncate".split()
_LOOKBACK = max(map(len, _SQL)) + 1  # Includes the character before a split keyword.
_UNVERIFIED = re.compile(rf"(?i)(?<![a-z0-9_])(?:{'|'.join(_SQL)})(?![a-z0-9_])|```")
# Include the four non-ASCII letters that also match [a-z] with re.IGNORECASE.
_WORD = ascii_letters + digits + "_`İıſK"


class _AnswerText:
    """Buffer unfinished words but scan only new input and its left boundary."""

    def __init__(self):
        self.length = 0
        self.parts = []
        self.tail = ""

    def add(self, text):
        if not isinstance(text, str) or self.length + len(text) > 65536:
            raise ValueError
        if not text:
            return ""
        self.length += len(text)
        scan = self.tail + text
        match = _UNVERIFIED.search(scan)
        if match and (match.end() < len(scan) or scan.endswith("```")):
            raise ValueError
        # A cropped word cannot start a new match. Keep the preceding character for
        # every keyword that could still be completed by the next delimiter.
        after_newline = self.tail.endswith("\n")
        self.tail = "_" + scan[-_LOOKBACK:] if len(scan) > _LOOKBACK else scan
        # The journal historically held a trailing word even when followed by
        # a single final newline (the $ anchor). Preserve that event boundary.
        if text[-1] == "\n" and len(scan) > 1 and scan[-2] in _WORD:
            complete = text[:-1].rstrip(_WORD)
        else:
            complete = text.rstrip(_WORD)
        # A keyword at the current edge might continue into a safe identifier.
        # Keep the entire pending event private until that ambiguity is resolved.
        if match or (not complete and not after_newline):
            self.parts.append(text)
            return ""
        delta = "".join(self.parts) + complete
        self.parts = [text[len(complete) :]]
        return delta

    def finish(self):
        if _UNVERIFIED.search(self.tail):
            raise ValueError
        return "".join(self.parts)


def _close_stream(stream):
    with suppress(ValueError, Exception):
        stream.close()


@contextmanager
def _managed_stream(sandbox, req):
    """Close stream cleanly; if a reader holds next(), cancel sandbox once to unblock it."""
    stream = sandbox.stream(req)
    cancelled = False

    def cancel_once():
        nonlocal cancelled
        if not cancelled and hasattr(sandbox, "cancel"):
            cancelled = True
            with suppress(Exception):
                sandbox.cancel(req.run_id)

    try:
        yield stream, cancel_once
    finally:
        try:
            stream.close()
        except ValueError:
            cancel_once()


def _answer_frames(
    stream,
    context,
    factory,
    authorized,
    *,
    clock=time.monotonic,
    cancel=None,
    recheck_interval=1.0,
):
    """Only the producer scans and writes. No transaction spans a runner read."""

    def flush(batch):
        if batch:
            # A concurrent stop may already have committed. Recheck inside
            # this short transaction and never replay a rejected batch.
            with factory.begin() as db:
                append(db, authorized(db), "message.delta", delta=batch)

    answer = _AnswerText()
    first = True
    reader = ThreadPoolExecutor(max_workers=1, thread_name_prefix="chat-read")
    pending = None

    def read_next(future=None):
        nonlocal pending
        pending = future or reader.submit(next, stream)
        while True:
            try:
                result = pending.result(timeout=recheck_interval)
                pending = None
                return result
            except TimeoutError:
                if pending.done():
                    result = pending.result()
                    pending = None
                    return result
                with factory() as db:
                    authorized(db)

    try:
        frame = read_next(reader.submit(stream.send, context))
        while True:
            if frame["type"] != "text":
                flush(answer.finish())
                answer.parts.clear()
                yield frame, answer.length
                frame = read_next()
                continue
            batch = answer.add(frame["text"])
            if not batch:
                frame = read_next()
                continue
            deadline = clock() + 0.080
            pending = None
            fetched = False
            try:
                while (
                    not first
                    and len(batch) < 64
                    and not batch.endswith(("。", "！", "？", "!", "?", "\n"))
                ):
                    remaining = deadline - clock()
                    if remaining <= 0:
                        break
                    pending = reader.submit(next, stream)
                    if not wait([pending], timeout=remaining).done:
                        break
                    frame = pending.result()
                    pending = None
                    if frame["type"] != "text":
                        fetched = True
                        break
                    batch += answer.add(frame["text"])
            finally:
                # Also commit the verified prefix on EOF or a reader/scanner error.
                flush(batch)
            first = False
            if pending is not None:
                frame = read_next(pending)
            elif not fetched:
                frame = read_next()
    finally:
        if pending is not None and not pending.done():
            if cancel is not None:
                with suppress(Exception):
                    cancel()
            pending.add_done_callback(lambda _: _close_stream(stream))
        reader.shutdown(wait=False, cancel_futures=True)


def _related(node, links, nodes, ranked, question):
    """Prefer named scenario members, then its overview. Follow only issued links."""
    members = [link for link in links if "section_count" not in link]
    if node["kind"] == "scenario":
        named = {
            link["ref"]
            for link in members
            if evidence.strong_term(
                question.casefold(),
                link["ref"],
                nodes[link["ref"]]["name"],
                nodes[link["ref"]]["payload"],
            )
        }
        selected = named or set(node["payload"].get("overview_metrics", []))
        members = [link for link in members if link["ref"] in selected] if selected else members[:1]
    yield from members
    for link in links:
        if "section_count" in link:
            # Prefer an already ranked chapter of this exact topic, otherwise its issued start.
            yield ranked.get(link["ref"], link)


def _read_for_answer(state, ctx, result, decision, trace, authorize):
    hits = result["c_zone_hits"]
    if decision.execution_notice:
        hits[:] = [h for h in hits if h["entity_ref"] in decision.selected_refs]
        result["ambiguity_candidates"] = []
        for hit in hits:
            if not hit.get("source_path"):
                hit["detail"] = hit["description"]
    if not any(hit.get("source_path") for hit in hits) or decision.options or decision.reason:
        return ""
    release, _, question = ctx._choice_search
    nodes = {n["id"]: n for n in release.manifest["graph"] if n["zone"] == "C"}
    ranked = {}
    for hit in hits:
        if hit["source_path"]:
            ranked.setdefault(
                hit["entity_ref"],
                dict(
                    ref=hit["entity_ref"],
                    **{k: hit[k] for k in ("source_path", "anchor", "start_line", "end_line")},
                ),
            )
    root = next(
        (
            h
            for h in hits
            if h["source_path"]
            and (
                h["entity_kind"] in {"scenario", "pending_metric", "knowledge"}
                or (h["entity_kind"] == "metric" and not decision.selected_refs)
                or h["entity_ref"] in (decision.selected_refs or [])
            )
        ),
        None,
    )
    if not root:
        return ""
    queue = deque([ranked[root["entity_ref"]]])
    seen = set()
    ctx.detail_refs = {}
    # Bound release verifications as well as returned characters, even for a wide DAG.
    while queue and len(seen) < 8:
        link = queue.popleft()
        key = link["ref"], link["anchor"]
        if key in seen:
            continue
        seen.add(key)
        prior_usage = authorize()
        try:
            with trace.tool("read_knowledge_doc") if trace else nullcontext():
                reading = evidence.read(
                    state,
                    ctx,
                    dict(zone="C", path=link["source_path"], anchor=link["anchor"]),
                    structured=True,
                    prior_usage=prior_usage,
                )
        except AppError as exc:
            if exc.code == "READ_BUDGET_EXCEEDED":
                return " " + exc.message
            raise
        node = nodes[link["ref"]]
        hit = next((h for h in hits if (h["entity_ref"], h["anchor"]) == key), None)
        if hit is None:
            hit = dict(
                entity_ref=node["id"],
                entity_kind=node["kind"],
                display_name=node["name"],
                description=node["payload"].get("description") or node["name"],
                **{k: link[k] for k in ("source_path", "anchor", "start_line", "end_line")},
            )
            hits.append(hit)
        hit["detail"] = reading.text
        ctx.detail_refs[key] = reading.dependencies
        queue.extend(_related(node, reading.references, nodes, ranked, question))
    return ""


_LIMITATION_PATTERNS = (
    (
        re.compile(
            r"分母\s*(?:等于|为|=)\s*(?:零|0)\s*(?:时\s*)?"
            r"(?:留空|为空|返回空|不返回数值|不返回|不计算|返回\s*(?:null|NULL))"
        ),
        "分母为零时不返回数值",
    ),
    (re.compile(r"分母\s*(?:等于|为|=)\s*(?:零|0)(?!\s*时)"), "分母为零"),
    (re.compile(r"(?:暂不可取数|不可取数|不能取数)"), "暂不可取数"),
    (re.compile(r"证据不足"), "证据不足"),
    (re.compile(r"待绑定"), "待绑定"),
    (re.compile(r"依赖失效"), "依赖失效"),
    (re.compile(r"口径受损"), "口径受损"),
)
_UNRECOGNIZED_RESTRICTION = re.compile(
    r"分母|不返回|不可|不能|不允许|仅允许|仅限|禁止|不得|暂不|受限|限制|约束|禁忌|留空|为空|返回空|填充|审批|保密|敏感"
)


def _extract_limitations(hit):
    explicit = hit.get("limitations")
    if isinstance(explicit, list):
        return list(explicit)
    desc = hit.get("description")
    if not isinstance(desc, str):
        return None
    limitations = []
    remaining = desc
    for pattern, label in _LIMITATION_PATTERNS:
        if pattern.search(remaining):
            if label not in limitations:
                limitations.append(label)
            remaining = pattern.sub("", remaining)
    if _UNRECOGNIZED_RESTRICTION.search(remaining):
        return None
    return limitations


def citations(state, ctx, data):
    anchors = {
        (e["doc_id"], e["line_range"]): e["version_id"]
        for e in ctx.evidence.values()
        if e["zone"] == "A"
    }
    release = ctx._choice_search[0] if hasattr(ctx, "_choice_search") else None
    for chunk in (() if release and release.a_frozen else data["a_zone_chunks"]):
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
        # Persist structured policy flags with the approved C-zone hit.
        # If unrecognized restriction wording remains, set limitations=None so sharing fails closed.
        limitations = _extract_limitations(hit)
        yield dict(
            limitations=limitations,
            detail=hit.get("detail")
            or hit["display_name"] + " · " + hit["entity_kind"] + " · " + hit["entity_ref"],
            zone="C",
            ref=hit["entity_ref"],
            display_name=hit["display_name"],
            excerpt=hit["description"],
            detail_refs=getattr(ctx, "detail_refs", {}).get((hit["entity_ref"], hit["anchor"]), []),
            source_path=hit["source_path"],
            anchor=hit["anchor"],
            start_line=hit["start_line"],
            end_line=hit["end_line"],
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


def launch(request, req, kind):
    """Run independently of the subscriber. A disconnected loop can miss the notification."""
    app = request.app.state
    observation = request.state.observation
    completion = request.state.chat_completion = SimpleNamespace(finished=False, wake=None)

    def run():
        try:
            produce(app, req, kind, observation)
        finally:
            completion.finished = True
            if completion.wake:
                with suppress(RuntimeError):
                    completion.wake()

    Thread(target=run, daemon=True).start()


def _history(db, run, settings, ctx):
    if run.is_evaluation or not hasattr(ctx, "_choice_search"):
        return []
    previous = db.scalars(
        select(ChatRun)
        .where(
            ChatRun.session_id == run.session_id,
            ChatRun.project_id == run.project_id,
            ChatRun.user_id == run.user_id,
            ChatRun.release_id == run.release_id,
            ChatRun.backend == run.backend,
            ChatRun.status == "completed",
            ChatRun.is_evaluation.is_(False),
            ChatRun.created_at < run.created_at,
        )
        .order_by(ChatRun.created_at.desc())
        .limit(3)
    )
    release = ctx._choice_search[0]
    view = release.manifest
    nodes = {n["id"] for n in view["graph"] if n["zone"] == "C"} - view["quarantine"].keys()
    summaries = []
    for prior in previous:
        if (
            not prior.context_manifest
            or prior.context_manifest.get("attachments")
            or prior.context_manifest.get("skills")
        ):
            continue
        try:
            if release.a_frozen and prior.clarification and document_option(
                clarifications.selected(prior.clarification)
            ):
                continue
            events = share_preview._visible(db, prior, settings)
            question, answer, _ = share_preview._summarize(events, prior)
        except (AppError, KeyError, TypeError, ValueError, StopIteration):
            continue
        if any(e.event == "gap.reported" or e.data.get("citations_hidden") for e in events):
            continue
        plan = next((e.data["plan_summary"] for e in events if e.event == "sql.validated"), None)
        if plan:
            refs = plan["selected_refs"]
        elif prior.clarification:
            refs = clarifications.selected(prior.clarification)["selected_refs"]
        else:
            refs = []
        if len(refs) > 12 or not set(refs) <= nodes:
            continue
        summaries.append(dict(question=question, selected_refs=refs, answer_summary=answer))
    return summaries[::-1]


def _explain_only(
    result, decision, notice, *, category: choices.DecisionCategory = "MAPPING_UNAVAILABLE",
    unavailable=False, notice_tables=(), keep_metadata=False,
):
    decision.category = category
    decision.can_generate_sql = False
    decision.answer_mode = result["answer_mode"] = "explanation_only"
    decision.mapping_unavailable |= unavailable
    decision.execution_notice = notice
    decision.notice_tables = list(notice_tables)
    if not keep_metadata:
        decision.metadata_columns.clear()
        result["b_zone_tables"] = []
    result["similar_tickets"] = []


def _ground(ctx, result, decision, question, dialect, *, state=None):
    result["answer_mode"] = decision.answer_mode
    result.pop("sql_context", None)
    result["can_generate_sql"] = False
    for hit in result["c_zone_hits"]:
        for key in ("base_table_refs", "required_filters", "dialect_expressions"):
            hit.pop(key, None)
    result["semantic_context"] = grounding.semantic_context(result["c_zone_hits"])
    refs = decision.selected_refs or []
    if not decision.can_generate_sql and not refs:
        return
    release, zones, _ = ctx._choice_search
    view = release.manifest
    schema = None
    if "B" in zones and view.get("b_version"):
        scope = physical_scope(question)
        tables = (
            [scope["table"]]
            if scope
            else grounding.active_physical_tables(view, refs, dialect=dialect)
        )
        if tables:
            try:
                schema = grounding.schema_for_turn(state, release, tables)
            except AppError as exc:
                return _explain_only(
                    result,
                    decision,
                    f"{exc.message}，无法核验最新数仓快照，仅提供解释，不生成 SQL。",
                    category="TECHNICAL_FAILURE",
                    unavailable=True,
                    notice_tables=tables,
                )
            if refs and (
                findings := grounding.check_active_physical_drift(
                    view, refs, schema, dialect=dialect
                )
            ):
                notice, notice_tables = grounding.format_drift_notice(
                    findings, quarantine=view.get("quarantine")
                )
                return _explain_only(
                    result,
                    decision,
                    notice,
                    category="PHYSICAL_DRIFT",
                    unavailable=True,
                    notice_tables=notice_tables,
                    keep_metadata=bool(not decision.can_generate_sql and decision.metadata_columns),
                )
    if not decision.can_generate_sql:
        return
    sql = (
        grounding.sql_context(view, refs, question, dialect, live_schema=schema) if schema else None
    )
    if not sql:
        _explain_only(
            result, decision, "当前发布的物理依据不完整或超出预算，仅解释业务定义，不生成 SQL。"
        )
    else:
        for hit in result["semantic_context"]:
            metric = sql.get("metrics", {}).get(hit["entity_ref"])
            if metric and metric.get("required_filters"):
                hit["required_filters"] = metric["required_filters"]
        result["sql_context"] = sql
        result["can_generate_sql"] = True
        tables = {d["table_fqn"] for d in sql.get("datasets", {}).values()}
        if "physical_check" in sql:
            tables.add(sql["physical_check"]["table_fqn"])
        # Do not copy the broad table search or grain hints into a scoped check.
        result["b_zone_tables"] = [dict(table_fqn=table) for table in sorted(tables)]


def _source_projection(decision, result):
    pure_zone_a = (
        decision.answer_mode == "explanation_only"
        and not result.get("c_zone_hits")
        and not result.get("b_zone_tables")
        and result.get("metadata_context") is None
        and not decision.mapping_unavailable
    )
    fields = {} if pure_zone_a else {"answer_mode": decision.answer_mode}
    if decision.mapping_unavailable:
        fields["mapping_unavailable"] = True
    if decision.execution_notice:
        fields["execution_notice"] = decision.execution_notice
        fields["_notice_tables"] = sorted(set(decision.notice_tables))
        fields["_notice_refs"] = sorted(set(decision.selected_refs or ()))
    if result.get("metadata_context") is not None:
        fields["metadata_context"] = result["metadata_context"]
    return fields


def produce(state, req, kind, trace=None):
    if trace:
        trace.bind("web", req.session_id)
    factory = create_session_factory(state.engine)

    def authorized(db):
        run = find(db, req.session_id, req.run_id, lock=True, internal=True)
        grants.verify(db, req.mcp_token, "mcp", req.project_id, req.run_id)
        return run

    def check_access():
        from semantica_agent.modules.mcp.turn import read_usage

        with factory() as db:
            return read_usage(db, authorized(db))

    def emit(event, **fields):
        with factory.begin() as db:
            append(db, authorized(db), event, **fields)

    error = "RUN_INTERRUPTED"
    try:
        with factory.begin() as db:
            run = authorized(db)
            is_evaluation = run.is_evaluation
            dialect = run.dialect
            card = run.clarification
            shared_summary = db.get(ChatSession, req.session_id).shared_summary
        with _managed_stream(state.chat_sandbox, req) as (stream, cancel_sandbox):
            if next(stream)["type"] != "ready":
                raise ValueError
            if not card:
                emit(
                    "session.ready",
                    pod_status="ready",
                    release_id=req.release_id,
                    backend=req.backend,
                    **turn_metadata(req.attachments, req.skills),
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
                decision = choices.assess(state, ctx, result, kind, req.question, dialect=dialect)
                if card:
                    clarifications.scope_answer(result, decision, card)
                    decision.category = "ANSWER"
                    choices.restore_metadata(ctx, result, decision)
                notice += _read_for_answer(state, ctx, result, decision, trace, check_access)
                if not is_evaluation:
                    from semantica_agent.modules.mcp.turn import record_search

                    with factory.begin() as db:
                        record_search(db, authorized(db), ctx)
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
                kind == "warehouse"
                and decision.category == "ANSWER"
                and decision.can_generate_sql
                and not decision.options
                and not any(r.startswith("metric:") for r in decision.selected_refs or [])
                and not physical_scope(req.question)
            ):
                decision.category = "CLARIFY"
                decision.reason = UNKNOWN
            if is_evaluation and kind == "warehouse" and decision.mapping_unavailable:
                emit("run.failed", code=MAPPING_UNAVAILABLE)
                return
            if (
                decision.category == "KNOWLEDGE_GAP"
                or (not refs and not (decision.mapping_unavailable and decision.execution_notice))
                or decision.reason
                or (result["ambiguity_candidates"] and not decision.options)
            ):
                if is_evaluation:
                    error = "EVIDENCE_INSUFFICIENT"
                    raise ValueError
                stream.close()
                if decision.category != "KNOWLEDGE_GAP":
                    emit(
                        "message.delta",
                        delta=decision.reason or decision.execution_notice or "无法核验本轮依据。",
                        _notice=True,
                        _notice_tables=decision.notice_tables,
                        _notice_refs=decision.selected_refs or [],
                    )
                    emit("run.completed", execution_restricted=True)
                    return
                from semantica_agent.modules.distillation.feedback import project_lock

                with trace.tool("report_knowledge_gap") if trace else nullcontext():
                    with factory.begin() as db:
                        project = project_lock(db, req.project_id, req.user_id, "ask:chat")
                        clarifications.report_gap(
                            db,
                            authorized(db),
                            project,
                            decision.reason or "当前发布中缺少足够的可核验证据，已停止生成 SQL。",
                            result,
                            ctx._choice_search[0].manifest
                            if hasattr(ctx, "_choice_search")
                            else None,
                        )
                return
            if decision.options and not card:
                stream.close()
                with factory.begin() as db:
                    clarifications.pause(
                        db, authorized(db), decision, refs, req.attachments, state.settings
                    )
                return
            if not card:
                clarifications.scope_answer(result, decision, card)
            _ground(ctx, result, decision, req.question, dialect, state=state)
            if is_evaluation and kind == "warehouse" and decision.mapping_unavailable:
                emit("run.failed", code=MAPPING_UNAVAILABLE)
                return
            if decision.answer_mode == "metadata_discovery" or decision.metadata_columns:
                release, zones, _ = ctx._choice_search
                if "B" not in zones:
                    raise evidence.unavailable()
                with factory() as db:
                    authorized(db)
                    result["metadata_context"] = grounding.metadata_context(
                        db,
                        release.manifest,
                        result["b_zone_tables"],
                        req.question,
                        source_columns=decision.metadata_columns or None,
                    )
            error = "RUN_INTERRUPTED"
            if decision.execution_notice:
                notice += " " + decision.execution_notice
                emit(
                    "message.delta",
                    delta=decision.execution_notice + "\n",
                    _notice=True,
                    _notice_tables=sorted(set(decision.notice_tables)),
                    _notice_refs=sorted(set(decision.selected_refs or ())),
                )
            context = dict(result, notice=notice)
            with factory() as db:
                history = _history(db, db.get(ChatRun, req.run_id), state.settings, ctx)
                if shared_summary:
                    shared_summary = shares.visible_summary(db, req.project_id, shared_summary)
                authorized(db)
            if history:
                context["conversation_summary"] = history
            if shared_summary:
                context["shared_summary"] = shared_summary
            source = _source_projection(decision, result)
            restricted = bool(
                decision.answer_mode in ("metadata_discovery", "explanation_only")
                or decision.mapping_unavailable
                or decision.execution_notice
            )
            has_plan = False
            for frame, answer_length in _answer_frames(
                stream, context, factory, authorized, cancel=cancel_sandbox
            ):
                if frame["type"] == "sql" and restricted:
                    # Discard unsolicited SQL. Preserve only the authorized definition.
                    if not answer_length:
                        for hit in result["c_zone_hits"]:
                            emit("message.delta", delta=hit["description"])
                    emit("run.completed", execution_restricted=True, **source)
                    return
                elif (
                    frame["type"] == "sql"
                    and kind == "warehouse"
                    and decision.can_generate_sql
                    and result.get("sql_context")
                    and not has_plan
                ):
                    from ..distillation.interaction_traces import record_web_sql

                    with factory.begin() as db:
                        run = authorized(db)
                        dialect = run.dialect
                        plan = message_plan(
                            db.get(ChatSession, req.session_id),
                            run.message_id,
                            req.release_id,
                            decision.selected_refs or set(),
                        )
                        if not is_evaluation:
                            record_web_sql(db, plan, frame["sql"], "draft")
                    with trace.tool("validate_sql") if trace else nullcontext():
                        checked = evaluate(state, plan, frame["sql"], dialect)
                        if not checked["valid"]:
                            # Only credit a specific S09 rejection, never a generic parser
                            # failure, missing JOIN path or an earlier partial answer.
                            if (
                                is_evaluation
                                and not answer_length
                                and checked["errors"]
                                in (
                                    ["fanout_grain_check · 右侧度量可能重复，请按公共键预聚合"],
                                    ["fanout_grain_check · 跨事实表请在两端先按完整公共键聚合"],
                                )
                            ):
                                emit("run.failed", code=JOIN_FANOUT)
                                return
                            if not is_evaluation:
                                with factory.begin() as db:
                                    authorized(db)
                                    record_web_sql(
                                        db,
                                        plan,
                                        frame["sql"],
                                        "validation_failed",
                                        replace_draft=True,
                                    )
                                tables = referenced_tables(
                                    ctx._choice_search[0].manifest,
                                    selected_refs=plan.selected_refs,
                                    sql=frame["sql"],
                                    dialect=dialect,
                                    physical_scope=physical_scope(req.question),
                                )
                                emit(
                                    "message.delta",
                                    delta="取数已阻断 · "
                                    + "、".join(plan.selected_refs)
                                    + " · "
                                    + "；".join(checked["errors"]),
                                    _notice=True,
                                    _notice_tables=sorted(tables),
                                    _notice_refs=plan.selected_refs,
                                )
                                emit("run.completed", execution_restricted=True, **source)
                                return
                            raise ValueError
                    with factory.begin() as db:
                        run = authorized(db)
                        require_active(db, plan)
                        db.add(plan)
                        if not is_evaluation:
                            record_web_sql(db, plan, frame["sql"], "validated", replace_draft=True)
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
                elif frame["type"] == "completed" and (answer_length or has_plan):
                    with factory.begin() as db:
                        run = authorized(db)
                        if card:
                            run.resolved_clarification = clarifications.selected(card)["title"]
                        flags = {"execution_restricted": True} if decision.execution_notice else {}
                        append(db, run, "run.completed", **source, **flags)
                    return
                else:
                    raise ValueError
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
