"""Sanitized business inbox. Page immutable projections, never live ORM objects."""

import base64
import hmac
import json
import zlib
from collections import Counter, defaultdict
from datetime import datetime
from math import ceil
from time import time
from typing import Literal

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select

from semantica_agent.core.envelope import ApiEnvelope
from semantica_agent.core.errors import AppError
from semantica_agent.core.request_context import get_request_id, reply
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.iam.models import AuthAuditLog
from semantica_agent.modules.iam.usecases import _as_utc

from ..evolution_models import EvolutionVerificationRun as Run
from ..feedback import checked
from ..feedback_router import authorized
from ..models import DistillationProposal as Proposal
from . import clustering as c
from .verification import _published

router = APIRouter()
MAX_TOKEN = 24576


class InboxRow(BaseModel):
    case_id: str | None
    generation: int | None
    proposal_id: str | None
    priority: Literal["P0", "P1", "P2", "P3"]
    next_action: Literal[
        "wait_system", "wait_owner", "resolve_conflict", "review_proposal", "triage", "none"
    ]
    requires_action: bool
    source_channels: list[str]
    signal_count: int
    unique_reporters: int
    has_conflict: bool
    status: str
    target_ref: str | None
    title: str
    updated_at: datetime


class InboxPageData(BaseModel):
    items: list[InboxRow]
    page: int
    page_size: int
    total: int
    total_pages: int
    outstanding_total: int
    by_source: dict[str, int]
    non_additive: Literal[True] = True
    snapshot_id: str
    truncated: bool


class ClaimGroup(BaseModel):
    claim: str
    signal_ids: list[str]
    unique_reporters: int
    trigger_count: int
    authority_signal_ids: list[str]


class SignalDetail(BaseModel):
    signal_id: str
    channel: str
    evidence_role: str
    summary: str
    created_at: datetime


class ActionRecord(BaseModel):
    action: str
    reason: str
    created_at: datetime


class CaseDetailData(InboxRow):
    domain_key: str | None
    owner_user_id: str | None
    disposition: str | None
    disposition_reason: str
    claim_groups: list[ClaimGroup]
    signals: list[SignalDetail]
    actions: list[ActionRecord]


class CaseActionResult(BaseModel):
    case_id: str
    status: str
    generation: int


class CaseAction(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    action: Literal[
        "merge",
        "supplement",
        "answered_by_existing",
        "defer",
        "assign_domain_owner",
        "close_duplicate",
    ]
    expected_generation: int = Field(ge=1)
    reason: str = Field(default="", max_length=512)
    target_case_id: str | None = None
    target_expected_generation: int | None = Field(default=None, ge=1)
    domain_key: str | None = None
    owner_user_id: str | None = None

    @model_validator(mode="after")
    def require_merge_target(self):
        if self.action == "merge" and (
            not self.target_case_id or self.target_expected_generation is None
        ):
            raise ValueError("合并事项须提供目标事项及目标版本")
        return self


def _truncate_title(text: str) -> str:
    return text[:95] + "…" if len(text) > 96 else text


def _safe_title(candidate):
    if not candidate:
        return None
    cleaned = safe(candidate)
    if not cleaned or cleaned == "[已脱敏]":
        return None
    collapsed = " ".join(cleaned.split())
    if not collapsed or collapsed == "[已脱敏]":
        return None
    return _truncate_title(collapsed)


def _placeholder_title(target, *, has_proposal: bool) -> str:
    if target:
        return _truncate_title(target)
    return "待审提案" if has_proposal else "待归属事项"


def _inbox_title(proposal_title, summary, target, *, has_proposal: bool) -> str:
    for candidate in (proposal_title, summary):
        title = _safe_title(candidate)
        if title:
            return title
    return _placeholder_title(target, has_proposal=has_proposal)


def _row(case, channels, proposal, uid, published, *, summary=None, hydrate_title=False):
    conflict = bool(case and case.conflict_flag)
    state = case.state if case else proposal.status
    if proposal and proposal.status == "approved" and not conflict:
        if not case:
            state = "APPROVED"
        if state in ("APPROVED", "COMMITTED") and proposal.proposal_id in published:
            state = "PUBLISHED_UNVERIFIED"
    resolved = state == "VERIFIED_RESOLVED"
    waiting = state in ("INVESTIGATING", "APPROVED", "COMMITTED", "PUBLISHED_UNVERIFIED")
    others = state == "DEFERRED" or bool(case and case.owner_user_id and case.owner_user_id != uid)
    action = (
        "none"
        if resolved
        else "wait_system"
        if waiting
        else "wait_owner"
        if others
        else "resolve_conflict"
        if conflict
        else "review_proposal"
        if proposal
        else "triage"
    )
    target = case.target_ref if case else None
    if target:
        try:
            target = checked(target, 160, identifier="ref")
        except AppError:
            target = None
    return dict(
        case_id=case.case_id if case else None,
        generation=case.generation if case else None,
        proposal_id=proposal.proposal_id if proposal else None,
        priority=case.priority if case else "P2",
        next_action=action,
        requires_action=not (resolved or waiting or others),
        source_channels=sorted(channels),
        signal_count=case.signal_count if case else 0,
        unique_reporters=case.distinct_user_count if case else 0,
        has_conflict=conflict,
        status=state,
        target_ref=target,
        title=(
            _inbox_title(
                proposal.title
                if proposal and proposal.status in ("pending_review", "approved")
                else None,
                summary,
                target,
                has_proposal=bool(proposal and proposal.status in ("pending_review", "approved")),
            )
            if hydrate_title
            else _placeholder_title(target, has_proposal=bool(proposal))
        ),
        updated_at=max(_as_utc(o.updated_at) for o in (case, proposal) if o),
    )


def _snapshot(db, pid, uid):
    labels = defaultdict(set)
    for key, channel in db.execute(
        select(c.Link.case_id, c.Signal.channel)
        .join(c.Signal)
        .where(c.Link.project_id == pid, c.Signal.project_id == pid)
    ):
        labels[key].add(channel)
    proposals = {
        p.proposal_id: p
        for p in db.scalars(
            select(Proposal)
            .filter_by(project_id=pid)
            .where(Proposal.status.in_(["pending_review", "approved"]))
        )
    }
    rows = []
    linked_proposal_ids = set()
    published = _published(db, pid) if proposals else set()
    for case in db.scalars(
        select(c.Case).filter_by(project_id=pid).where(c.Case.state != "CLOSED")
    ):
        proposal = proposals.get(case.active_proposal_id)
        if proposal:
            linked_proposal_ids.add(case.active_proposal_id)
            labels[case.case_id].add(proposal.source)
        rows.append(_row(case, labels[case.case_id], proposal, uid, published))
    # A regressed case releases its proposal so a new draft can be created.
    linked_proposal_ids.update(
        db.scalars(select(Run.proposal_id).filter_by(project_id=pid, status="REGRESSED"))
    )
    rows.extend(
        _row(None, [p.source], p, uid, published)
        for key, p in proposals.items()
        if key not in linked_proposal_ids
    )
    return sorted(
        rows,
        key=lambda row: (
            row["priority"],
            -row["updated_at"].timestamp(),
            row["case_id"] or row["proposal_id"],
        ),
    )


def expired():
    return AppError.conflict("INBOX_SNAPSHOT_EXPIRED", "快照已过期，请保留草稿并刷新列表")


def _encode(payload, key):
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()
    if len(raw) > 512000:
        return None
    compressed = zlib.compress(raw)
    token = (
        base64.urlsafe_b64encode(hmac.digest(key, compressed, "sha256") + compressed)
        .rstrip(b"=")
        .decode()
    )
    return token if len(token) <= MAX_TOKEN else None


def _decode(token, key, binding):
    if len(token) > MAX_TOKEN:
        raise expired()
    try:
        raw = base64.b64decode(token + "=" * (-len(token) % 4), altchars=b"-_", validate=True)
        if base64.urlsafe_b64encode(raw).rstrip(b"=").decode() != token or not hmac.compare_digest(
            raw[:32], hmac.digest(key, raw[32:], "sha256")
        ):
            raise expired()
        payload = json.loads(zlib.decompress(raw[32:]))
        if payload["binding"] != binding or payload["exp"] <= time():
            raise expired()
        return payload
    except (KeyError, ValueError, TypeError, zlib.error):
        raise expired() from None


def _matches(row, selected, view):
    return (selected == "all" or selected in row["source_channels"]) and (
        view == "all"
        or view == "actionable"
        and row["requires_action"]
        or view == "waiting_others"
        and row["next_action"] == "wait_owner"
        or view == "waiting_system"
        and row["next_action"] == "wait_system"
    )


def _page(db, pid, entries):
    # Membership is frozen in the snapshot token; deleted or foreign rows invalidate the page.
    # Titles are hydrated per page so business text never inflates or leaks through snapshot_id.
    case_ids = {row["case_id"] for row in entries if row["case_id"]}
    proposal_ids = {row["proposal_id"] for row in entries if row["proposal_id"]}
    if case_ids:
        existing_cases = set(
            db.scalars(
                select(c.Case.case_id).where(c.Case.project_id == pid, c.Case.case_id.in_(case_ids))
            )
        )
        if existing_cases != case_ids:
            raise expired()
    proposal_titles = {}
    if proposal_ids:
        found = list(
            db.execute(
                select(Proposal.proposal_id, Proposal.title).where(
                    Proposal.project_id == pid, Proposal.proposal_id.in_(proposal_ids)
                )
            )
        )
        if len(found) != len(proposal_ids):
            raise expired()
        proposal_titles = dict(found)
    need_summary_cases = {
        row["case_id"]
        for row in entries
        if row["case_id"] and not _safe_title(proposal_titles.get(row["proposal_id"]))
    }
    summaries = {}
    if need_summary_cases:
        for key, summary in db.execute(
            select(c.Link.case_id, c.Signal.redacted_summary)
            .join(c.Signal)
            .where(
                c.Link.project_id == pid,
                c.Signal.project_id == pid,
                c.Link.case_id.in_(need_summary_cases),
            )
            .order_by(c.Signal.created_at, c.Signal.signal_id)
        ):
            if key not in summaries:
                cleaned = _safe_title(summary)
                if cleaned:
                    summaries[key] = cleaned
    return [
        {
            **row,
            "title": _inbox_title(
                proposal_titles.get(row["proposal_id"]) if row["proposal_id"] else None,
                summaries.get(row["case_id"]) if row["case_id"] else None,
                row["target_ref"],
                has_proposal=bool(row["proposal_id"]),
            ),
        }
        for row in entries
    ]


@router.get("/inbox")
def inbox(
    request: Request,
    project_id: str,
    view: Literal["actionable", "waiting_others", "waiting_system", "all"] = "all",
    source: str | None = None,
    channel: str | None = None,
    snapshot_id: str | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
) -> ApiEnvelope[InboxPageData]:
    uid = authorized(request, project_id).user.user_id
    engine = request.app.state.engine
    selected = source or channel or "all"
    binding = dict(
        project_id=project_id, user_id=uid, view=view, source_filter=selected, page_size=page_size
    )
    key = hmac.digest(
        request.app.state.settings.auth_secret_key.encode(), b"semantica/inbox/v1", "sha256"
    )
    if page > 1 and snapshot_id is None:
        raise expired()
    with create_session_factory(engine).begin() as db:
        c.synchronize(db, project_id, uid)
        if snapshot_id is not None:
            payload = _decode(snapshot_id, key, binding)
        else:
            cutoff = time()
            rows = _snapshot(db, project_id, uid)
            outstanding = [r for r in rows if r["status"] != "VERIFIED_RESOLVED"]
            matches = [r for r in rows if _matches(r, selected, view)]
            payload = dict(
                binding=binding,
                cutoff_ts=cutoff,
                exp=cutoff + 300,
                outstanding_total=len(outstanding),
                by_source=dict(
                    Counter(label for row in outstanding for label in row["source_channels"])
                ),
                rows=[InboxRow(**r).model_dump(mode="json") for r in matches[:500]],
            )
            while True:
                payload["truncated"] = len(matches) > len(payload["rows"])
                snapshot_id = _encode(payload, key)
                if snapshot_id:
                    break
                if len(payload["rows"]) <= page_size:
                    raise expired()
                payload["rows"] = payload["rows"][: max(page_size, len(payload["rows"]) // 2)]
        page_rows = _page(
            db, project_id, payload["rows"][(page - 1) * page_size : page * page_size]
        )
        total = len(payload["rows"])
        return reply(
            request,
            InboxPageData(
                items=page_rows,
                page=page,
                page_size=page_size,
                total=total,
                total_pages=ceil(total / page_size),
                outstanding_total=payload["outstanding_total"],
                by_source=payload["by_source"],
                snapshot_id=snapshot_id,
                truncated=payload["truncated"],
            ),
        )


def safe(value):
    if not value:
        return ""
    try:
        return checked(value, multiline=True)
    except AppError:
        return "[已脱敏]"


@router.get("/cases/{case_id}")
def detail(request: Request, project_id: str, case_id: str) -> ApiEnvelope[CaseDetailData]:
    actor = authorized(request, project_id)
    with create_session_factory(request.app.state.engine).begin() as db:
        c.synchronize(db, project_id, actor.user.user_id)
        case = db.scalar(select(c.Case).filter_by(project_id=project_id, case_id=case_id))
        if not case:
            raise AppError.not_found("CASE_NOT_FOUND", "事项不存在")
        signals = c.case_signals(db, project_id, case_id)
        audit = db.scalars(
            select(AuthAuditLog)
            .filter_by(project_id=project_id, target_id=case_id)
            .where(AuthAuditLog.action.startswith("case_"))
            .order_by(AuthAuditLog.created_at)
        )
        proposal = db.scalar(
            select(Proposal).filter_by(project_id=project_id, proposal_id=case.active_proposal_id)
        )
        published = (
            _published(db, project_id, proposal_id=case.active_proposal_id) if proposal else set()
        )
        summary = next(
            (cleaned for s in signals if (cleaned := _safe_title(s.redacted_summary))), None
        )
        row = _row(
            case,
            {s.channel for s in signals},
            proposal,
            actor.user.user_id,
            published,
            summary=summary,
            hydrate_title=True,
        )
        row.update(
            domain_key=case.domain_key,
            owner_user_id=case.owner_user_id,
            disposition=case.disposition,
            disposition_reason=safe(case.disposition_reason),
            claim_groups=[dict(g, claim=safe(g["claim"])) for g in c.claim_groups(signals)],
            signals=[
                dict(
                    signal_id=s.signal_id,
                    channel=s.channel,
                    evidence_role=s.evidence_role,
                    summary=safe(s.redacted_summary),
                    created_at=s.created_at,
                )
                for s in signals
            ],
            actions=[
                dict(
                    action=a.action.removeprefix("case_"),
                    reason=safe(a.reason_code),
                    created_at=a.created_at,
                )
                for a in audit
            ],
        )
        return reply(request, CaseDetailData(**row))


@router.post("/cases/{case_id}/action")
def action(
    request: Request, project_id: str, case_id: str, payload: CaseAction
) -> ApiEnvelope[CaseActionResult]:
    actor = authorized(request, project_id)
    c.sync_before_review(request.app.state.engine, project_id, actor)
    with create_session_factory(request.app.state.engine).begin() as db:
        return reply(
            request,
            CaseActionResult(
                **c.dispose(db, project_id, case_id, actor, payload, get_request_id(request))
            ),
        )
