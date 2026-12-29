"""A choice scopes a single answer. It never authorizes warehouse execution."""

import json
import re
from datetime import timedelta
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import update

from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.builds.usecases import current_id
from semantica_agent.modules.credentials.crypto import decrypt_secret, encrypt_secret
from semantica_agent.modules.iam.usecases import _as_utc, _utc_now
from semantica_agent.modules.workspace.model_pool import personal_models

from . import attachments, grants, journal
from .models import ChatRun
from .sandbox import context_sha256


class ContinueAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    expected_revision: int = Field(ge=0)


class SelectMeaning(ContinueAnswer):
    selected_option_key: str = Field(min_length=1, max_length=512)


def conflict():
    return AppError.conflict("CLARIFICATION_CHANGED", "轮次或依据已变化，请刷新后重试")


def _binding(run, settings):
    return dict(
        settings=settings,
        owner_type="user",
        owner_id=run.user_id,
        purpose="chat_pause:" + run.run_id,
    )


def pause(db, run, decision, refs, files, settings):
    keys = {item["key"] for item in decision.options}
    sources = {c["ref"] for c in refs if c["zone"] in ("A", "C")}
    if not 2 <= len(keys) == len(decision.options) <= 5 or any(
        item["evidence_ref"] not in sources for item in decision.options
    ):
        raise ValueError
    card = dict(options=decision.options, revision=0)
    if files:
        card["files"] = encrypt_secret(json.dumps(files), **_binding(run, settings))
    run.clarification = card
    journal.append(
        db,
        run,
        "hitl.clarification",
        clarification_id=run.run_id,
        question=decision.question,
        scope="current_turn_only",
        revision=0,
        options=[
            {
                k: v
                for k, v in item.items()
                if k in {"key", "title", "description", "evidence_ref", "badge"}
            }
            for item in decision.options
        ],
    )
    # No Pod or live grant is kept while the user reads the options.
    run.expires_at = _utc_now() + timedelta(minutes=15)


def selected(card):
    return next(item for item in card["options"] if item["key"] == card["selected"])


def _choose(db, run, payload):
    card = run.clarification
    if card.get("selected") == payload.selected_option_key and payload.expected_revision in (
        card["revision"],
        card["revision"] - 1,
    ):
        return False
    if run.status not in ("clarifying", "planned") or card["revision"] != payload.expected_revision:
        raise conflict()
    if not any(item["key"] == payload.selected_option_key for item in card["options"]):
        raise AppError.invalid("INVALID_CHOICE", "请选择本轮提供的口径")
    _claim(db, run)
    run.clarification = dict(
        card, selected=payload.selected_option_key, revision=card["revision"] + 1
    )
    item = selected(run.clarification)
    journal.append(
        db,
        run,
        "plan.proposed",
        clarification_id=run.run_id,
        revision=run.clarification["revision"],
        selected_option_key=item["key"],
        summary=f"按「{item['title']}」回答。{item['description']}。依据 {item['evidence_ref']}。",
        can_generate_sql=item["can_generate_sql"],
    )
    return True


def _claim(db, run):
    # Recheck the cursor even on stores without SELECT FOR UPDATE.
    result = db.execute(
        update(ChatRun)
        .where(ChatRun.run_id == run.run_id, ChatRun.seq == run.seq, ChatRun.status == run.status)
        .values(status=run.status)
    )
    if result.rowcount != 1:
        raise conflict()


def _resume(db, chat, run, actor, pool, settings):
    _claim(db, run)
    card = dict(run.clarification)
    files = ()
    if "files" in card:
        version, nonce, ciphertext = card.pop("files")
        files = tuple(
            json.loads(
                decrypt_secret(
                    **_binding(run, settings),
                    key_version=version,
                    nonce_b64=nonce,
                    ciphertext_b64=ciphertext,
                )
            )
        )
    versions = {s["skill_id"]: s["version"] for s in run.context_manifest["skills"]}
    skills = attachments.load_skills(db, chat, actor, list(versions), versions)
    if context_sha256(files, skills) != run.context_manifest["sha256"]:
        raise conflict()
    if any(f["media_type"] == "image/png" for f in files):
        attachments.require_vision(pool, run)
    run.clarification = card
    run.login_session_id = actor.session_id
    run.expires_at = _utc_now() + timedelta(minutes=5)
    run.search_done = False
    journal.append(
        db, run, "clarification.resumed", clarification_id=run.run_id, revision=card["revision"]
    )
    return grants.sandbox_request(run, files, skills)


def handle(request, sid, cid, pid, payload):
    from .producer import launch
    from .router import _actor_scope, _audit, _build, _configuration, _owned, _reader

    state = request.app.state
    actor, pid = _actor_scope(request, pid)
    factory = create_session_factory(state.engine)
    choosing = isinstance(payload, SelectMeaning)
    pool = None if choosing else personal_models(state.engine, state.settings, actor=actor)
    req = None
    with factory.begin() as db:
        chat, project = _owned(db, actor, sid, pid, write=True)
        run = journal.find(db, sid, cid, lock=True)
        card = run.clarification
        if (
            not card
            or run.user_id != actor.user.user_id
            or run.project_id != chat.project_id
            or chat.lifecycle != "active"
        ):
            raise conflict()
        if run.status in {"planned", "clarifying"} and (
            _as_utc(run.expires_at) <= _utc_now()
            or run.active_slot != sid
            or current_id(db, chat.project_id) != run.release_id
        ):
            raise conflict()
        if run.status in {"cancelled", "failed"}:
            raise conflict()
        if choosing:
            if _choose(db, run, payload):
                _audit(db, actor, request, "chat_meaning_selected", chat)
        elif card["revision"] != payload.expected_revision or not card.get("selected"):
            raise conflict()
        elif run.status == "planned":
            _configuration(pool, project, run)
            if (
                not getattr(state, "chat_sandbox", None)
                or _build(db, state.settings, run.agent_runner) != run.runner_build
            ):
                raise conflict()
            req = _resume(db, chat, run, actor, pool, state.settings)
            _audit(db, actor, request, "chat_resumed", chat)
    if req:
        launch(request, req, project.project_type)
    return journal.subscribe(request, sid, cid, pid, 0, _reader)


def gap_terms(question, result, view=None):
    from semantica_agent.modules.distillation import feedback
    from semantica_agent.modules.retrieval.postgres import contains_term

    try:
        question = feedback.checked(question)
    except AppError:
        return "问题含敏感或受限内容，已隐去原文。", [], []
    remaining = question
    nodes = {n["id"]: n for n in view["graph"] if n["id"] not in view["quarantine"]} if view else {}
    known = set()
    for hit in result["c_zone_hits"]:
        if hit["entity_kind"] not in {
            "concept",
            "metric",
            "rule",
            "knowledge",
            "scenario",
            "segment",
            "pending_metric",
        }:
            continue
        ref = hit.get("entity_ref")
        if view and (ref not in nodes or not hit.get("source_path")):
            continue
        payload = nodes.get(ref, {}).get("payload", {})
        known.update(hit["display_name"].split(" / "))
        known.update((payload.get("ai_context") or {}).get("synonyms", []))
        known.update(filter(None, [ref, payload.get("display_name"), payload.get("name")]))
    known_folded = {term.casefold() for term in known}
    for term in sorted(known, key=len, reverse=True):
        if contains_term(remaining.casefold(), term.casefold()):
            ascii_left = term[0].isascii() and (term[0].isalnum() or term[0] in "_+-")
            ascii_right = term[-1].isascii() and (term[-1].isalnum() or term[-1] in "_+-")
            left = r"(?<![a-z0-9_+-])(?<![a-z0-9_]\.)" if ascii_left else ""
            right = r"(?![a-z0-9_+-]|\.[a-z0-9_])" if ascii_right else ""
            remaining = re.sub(left + re.escape(term) + right, " ", remaining, flags=re.I)
    parts = [
        p.strip(".")
        for p in re.split(
            r"请帮我|请问|请|统计|查询|汇总|计算|取数|多少|按|上月|本月|昨天|今天|以及|和|的"
            r"|[^\w.+-]+",
            remaining,
        )
    ]
    terms = list(
        dict.fromkeys(
            p
            for p in parts
            if 2 <= len(p) <= 120 and not p.isdecimal() and p.casefold() not in known_folded
        )
    )
    tables = []
    for item in result["b_zone_tables"][:12]:
        try:
            tables.append(feedback.checked(item["table_fqn"], 160))
        except AppError:
            continue
    return question, terms[:12], tables


def report_gap(db, run, project, reason, result, view=None):
    from semantica_agent.modules.distillation import feedback

    # Never promote attachments, transcript history or credentials into the queue.
    question, missing, tables = gap_terms(run.content, result, view)
    call = dict(tool="report_knowledge_gap", call_id=uuid4().hex)
    journal.append(db, run, "tool.call", args={}, **call)
    row = feedback.record(
        db,
        project=project,
        uid=run.user_id,
        channel="gaps",
        ref=run.run_id,
        release=run.release_id,
        backend=run.backend,
        question=question,
        missing=missing,
        tables=tables,
        searched=["当前项目已发布的可见证据"],
    )
    journal.append(
        db, run, "tool.result", summary="知识缺口已登记", citations=[], elapsed_ms=0, **call
    )
    journal.append(db, run, "gap.reported", gap_id=row.item_id, reason=reason)
    journal.append(db, run, "run.completed")


def scope_answer(result, decision, card):
    allowed_sources = set()
    if card:
        item = selected(card)
        allowed_sources.add(item["evidence_ref"])
        if item not in decision.options or decision.reason:
            raise conflict()
        result["selected_meaning"] = {
            key: item[key] for key in ("title", "description", "evidence_ref")
        }
        if item["evidence_ref"].startswith("quick_base/"):
            result["a_zone_chunks"] = [
                chunk
                for chunk in result["a_zone_chunks"]
                if chunk["file_path"] + "#" + chunk["line_range"] == item["evidence_ref"]
            ]
            if not result["a_zone_chunks"]:
                raise conflict()
        result["similar_tickets"] = []
        result["ambiguity_candidates"] = []
        decision.selected_refs = list(item["selected_refs"])
        decision.can_generate_sql = item["can_generate_sql"]
        decision.answer_mode = "semantic_query" if decision.can_generate_sql else "explanation_only"
        ref = item["evidence_ref"]
        if ref.startswith("metric:"):
            if decision.can_generate_sql and ref not in decision.selected_refs:
                raise conflict()
            if not decision.can_generate_sql:
                # Read-only cards carry no SQL refs. Keep the verified definition for grounding.
                decision.selected_refs = [ref]
                decision.execution_notice = item.get("execution_notice")
                decision.mapping_unavailable = item.get("mapping_unavailable", False)
    if decision.selected_refs is not None:
        result["c_zone_hits"] = [
            h
            for h in result["c_zone_hits"]
            if h["entity_ref"] in decision.selected_refs
            or h["entity_ref"] in allowed_sources
            or (not card and (h["entity_kind"] == "concept" or h.get("detail")))
        ]
    if decision.execution_notice:
        result["similar_tickets"] = []
        result["ambiguity_candidates"] = []
        result["c_zone_hits"] = [
            h for h in result["c_zone_hits"] if h["entity_ref"] in decision.selected_refs
        ]
    if (
        not decision.can_generate_sql
        and decision.answer_mode != "metadata_discovery"
        and not decision.metadata_columns
    ):
        result["b_zone_tables"] = []
