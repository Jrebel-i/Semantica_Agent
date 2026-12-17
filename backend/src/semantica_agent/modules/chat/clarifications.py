"""A choice scopes a single answer. It never authorizes warehouse execution."""

import json
from datetime import timedelta
from threading import Thread
from types import SimpleNamespace
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import update

from semantica_agent.core.errors import AppError
from semantica_agent.core.request_context import resolve_project_scope
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.builds.usecases import current_id
from semantica_agent.modules.credentials.crypto import decrypt_secret, encrypt_secret
from semantica_agent.modules.iam.usecases import _as_utc, _utc_now
from semantica_agent.modules.workspace.model_pool import personal_models

from . import attachments, grants, journal
from .models import ChatRun
from .sandbox import SandboxRequest, context_sha256


class ContinueAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    expected_revision: int = Field(ge=0)


class SelectMeaning(ContinueAnswer):
    selected_option_key: str = Field(min_length=1, max_length=512)


def conflict():
    return AppError(
        status_code=409, code="CLARIFICATION_CHANGED", message="轮次或依据已变化，请刷新后重试"
    )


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
        raise AppError(status_code=422, code="INVALID_CHOICE", message="请选择本轮提供的口径")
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
    _, skills, _ = attachments.consume(
        db,
        chat,
        actor,
        pool,
        SimpleNamespace(
            attachments=[],
            active_personal_skill_ids=list(versions),
            active_personal_skill_versions=versions,
        ),
    )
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
    return SandboxRequest(
        run.run_id,
        run.session_id,
        run.user_id,
        run.project_id,
        run.release_id,
        run.backend,
        run.model_id,
        run.thinking_level,
        run.content,
        grants.issue(run, "mcp"),
        grants.issue(run, "model"),
        attachments=files,
        skills=skills,
        agent_runner=run.agent_runner,
        runner_build=run.runner_build,
    )


def handle(request, sid, cid, pid, payload):
    from .producer import produce
    from .router import _actor, _audit, _build, _configuration, _owned, _reader

    state = request.app.state
    actor = _actor(request)
    pid = resolve_project_scope(request, pid)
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
        Thread(
            target=produce,
            args=(state, req, project.project_type, request.state.observation),
            daemon=True,
        ).start()
    return journal.subscribe(request, sid, cid, pid, 0, _reader)


def report_gap(db, run, project, reason):
    from semantica_agent.modules.distillation import feedback

    # Never promote attachments, transcript history or credentials into the queue.
    try:
        question = feedback.checked(run.content)
    except AppError:
        question = "问题含敏感或受限内容，已隐去原文。"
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
        missing=["可验证的业务口径或映射"],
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
        if (
            item["evidence_ref"].startswith("metric:")
            and item["evidence_ref"] not in decision.selected_refs
            and decision.can_generate_sql
        ):
            raise conflict()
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
    if not decision.can_generate_sql:
        result["b_zone_tables"] = []
