"""Sanitized business inbox. Page immutable projections, never live ORM objects."""

import base64
import hashlib
import hmac
import json
import math
import re
import zlib
from collections import Counter
from contextlib import contextmanager
from datetime import UTC, datetime
from math import ceil
from time import time
from typing import Literal

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select

from semantica_agent.core.envelope import ApiEnvelope
from semantica_agent.core.errors import AppError
from semantica_agent.core.request_context import get_request_id, reply
from semantica_agent.db.engine import create_session_factory, read_snapshot
from semantica_agent.modules.iam.authz import get_project_effective_permissions
from semantica_agent.modules.iam.models import AuthAuditLog
from semantica_agent.modules.iam.usecases import _as_utc

from ..evolution_models import EvolutionVerificationRun as Run
from ..feedback import checked
from ..feedback_router import authorized
from ..models import DistillationProposal as Proposal
from ..models import DistillationRevision as Revision
from . import clustering as c
from .review_work import (
    Stage,
    WorkKind,
    build_states,
    feedback_links,
    link_feedback,
    proposal_rows,
    stage_for,
    unlinked_rows,
)
from .verification import current_effective_proposals

router = APIRouter()
MAX_TOKEN = 24576
_PENDING_METRIC_RE = re.compile(r"待转正|待绑定|pending_metric:")
_NUMERIC_RE = re.compile(r"[+-]?\d+(?:\.\d+)?")
_MAX_TIMESTAMP_SEC = 253402300799.0  # 9999-12-31T23:59:59Z
_VALID_CASE_STATUSES = frozenset(
    {
        "OPEN",
        "INVESTIGATING",
        "NEEDS_REVIEW",
        "CONFLICTED",
        "APPROVED",
        "COMMITTED",
        "PUBLISHED_UNVERIFIED",
        "VERIFIED_RESOLVED",
        "REGRESSED",
        "DEFERRED",
        "CLOSED",
    }
)
_VALID_LAYERS = frozenset({"ontology", "mappings", "semantic", "scenarios", "knowledge"})
_VALID_PRIORITIES = frozenset({"P0", "P1", "P2", "P3"})
_VALID_NEXT_ACTIONS = frozenset(
    {
        "wait_system", "wait_owner", "resolve_conflict", "review_proposal", "triage", "none",
        "recover_commit", "recover_build",
    }
)
# Align target_ref prefix ownership with docs/specs/contracts.md and mapping_types.py:
# - ontology/*.ontology.yaml: concept, rule, pending_metric (scenarios use "scenarios")
# - semantic_models/*.semantic_model.yaml: dataset, field, metric, join (relationships live on
#   semantic models; dependencies.py groups join under "mapping" only for template impact).
# - mappings/*.mapping.yaml: mapping, segment, binding
# - knowledge/<domain>/<slug>.md: knowledge
_TARGET_LAYER = {
    "concept": "ontology",
    "rule": "ontology",
    "pending_metric": "ontology",
    "scenario": "scenarios",
    "dataset": "semantic",
    "field": "semantic",
    "metric": "semantic",
    "join": "semantic",
    "mapping": "mappings",
    "segment": "mappings",
    "binding": "mappings",
    "knowledge": "knowledge",
}


class InboxRow(BaseModel):
    work_key: str
    case_ids: list[str] = Field(default_factory=list)
    delivery_problem: Literal["failed", "needs_reconcile", "conflict", "build_failed"] | None = None
    stage: Stage | None = None
    work_kind: WorkKind | None = None
    work_id: str | None = None
    feedback_channel: Literal["gaps", "correction"] | None = None
    alignment_side: Literal["c_head", "c_live"] | None = None
    case_id: str | None
    generation: int | None
    proposal_id: str | None
    priority: Literal["P0", "P1", "P2", "P3"]
    next_action: Literal[
        "wait_system", "wait_owner", "resolve_conflict", "review_proposal", "triage", "none",
        "recover_commit", "recover_build",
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
    matched_total: int
    snapshot_total: int
    total_pages: int
    actionable_total: int = 0
    by_stage: dict[str, int] = Field(default_factory=dict)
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


def _row(
    case,
    channels,
    proposal,
    uid,
    published,
    *,
    summary=None,
    hydrate_title=False,
    permissions=(),
    build_state=None,
):
    conflict = bool(case and case.conflict_flag)
    state = case.state if case else proposal.status
    problem = None
    if (
        proposal
        and proposal.status == "approved"
        and not conflict
        and (
            not case
            or state in ("APPROVED", "COMMITTED", "PUBLISHED_UNVERIFIED", "VERIFIED_RESOLVED")
        )
    ):
        if proposal.proposal_id in published:
            if state != "VERIFIED_RESOLVED":
                state = "PUBLISHED_UNVERIFIED"
        else:
            state = "COMMITTED" if proposal.commit_status == "committed" else "APPROVED"
            if proposal.commit_status in ("failed", "needs_reconcile", "conflict"):
                problem = proposal.commit_status
            elif build_state == "failed":
                problem = "build_failed"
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
    recovery_permission = "builds:manage" if problem == "build_failed" else "knowledge:assets"
    can_recover = bool(
        problem and {recovery_permission, "admin:platform"}.intersection(permissions)
    )
    if can_recover:
        waiting = others = False
        action = "recover_build" if problem == "build_failed" else "recover_commit"
    target = case.target_ref if case else None
    if target:
        try:
            target = checked(target, 160, identifier="ref")
        except AppError:
            target = None
    return dict(
        work_key=f"proposal:{proposal.proposal_id}" if proposal else f"case:{case.case_id}",
        case_ids=[case.case_id] if case else [],
        delivery_problem=problem if can_recover else None,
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


def _unify(rows, reporters):
    """Keep one navigable representative per decision, preferring actionable cases."""
    groups = {}
    for row in rows:
        groups.setdefault(row["work_key"], []).append(row)
    result = []
    for group in groups.values():
        if len(group) == 1:
            result.append(group[0])
            continue
        primary = min(
            group,
            key=lambda r: (
                not r["requires_action"],
                r["status"] == "VERIFIED_RESOLVED",
                not r["has_conflict"],
                r["priority"],
                r["case_id"],
            ),
        )
        primary.update(
            _search_targets=sorted({r["target_ref"] for r in group if r["target_ref"]}),
            case_ids=sorted(r["case_id"] for r in group),
            source_channels=sorted({s for r in group for s in r["source_channels"]}),
            signal_count=sum(r["signal_count"] for r in group),
            unique_reporters=len({uid for r in group for uid in reporters[r["case_id"]]}),
            priority=min(r["priority"] for r in group),
            updated_at=max(r["updated_at"] for r in group),
            has_conflict=any(r["has_conflict"] for r in group),
        )
        result.append(primary)
    return result


def _snapshot(db, pid, uid, permissions, *, counts_only=False, settings=None):
    labels, links, reporters = feedback_links(db, pid)
    proposals, stages, origins = proposal_rows(db, pid)
    attempts = build_states(db, pid, proposals.values())
    rows = []
    linked_proposal_ids = set()
    approved = any(p.status == "approved" for p in proposals.values())
    published = current_effective_proposals(db, pid) if approved else set()
    case_rows = db.execute(
        select(
            c.Case.case_id,
            c.Case.generation,
            c.Case.active_proposal_id,
            c.Case.priority,
            c.Case.state,
            c.Case.conflict_flag,
            c.Case.owner_user_id,
            c.Case.target_ref,
            c.Case.signal_count,
            c.Case.distinct_user_count,
            c.Case.updated_at,
        ).where(c.Case.project_id == pid, c.Case.state != "CLOSED")
    ).all()
    for case in case_rows:
        proposal = proposals.get(case.active_proposal_id)
        if proposal:
            linked_proposal_ids.add(case.active_proposal_id)
            labels[case.case_id].add(proposal.source)
        rows.append(
            _row(
                case,
                labels[case.case_id],
                proposal,
                uid,
                published,
                permissions=permissions,
                build_state=attempts.get(proposal.build_job_id) if proposal else None,
            )
        )
    # A regressed case releases its proposal so a new draft can be created.
    if proposals:
        linked_proposal_ids.update(
            db.scalars(
                select(Run.proposal_id)
                .filter_by(project_id=pid, status="REGRESSED")
                .where(Run.proposal_id.is_not(None))
                .distinct()
            )
        )
    rows.extend(
        _row(
            None,
            [p.source],
            p,
            uid,
            published,
            permissions=permissions,
            build_state=attempts.get(p.build_job_id),
        )
        for key, p in proposals.items()
        if key not in linked_proposal_ids
    )
    titles = {pid_key: p.title for pid_key, p in proposals.items()}
    for row in rows:
        if sources := origins.get(row["proposal_id"]):
            row["source_channels"] = sorted(set(row["source_channels"]) | sources)
        link_feedback(row, links.get(row["case_id"]))
    rows = _unify(rows, reporters)
    for row in rows:
        row["stage"] = stage_for(row, stages)
    for row, title in unlinked_rows(db, pid, uid, permissions, settings=settings):
        rows.append(row)
        titles[row["work_id"]] = title
    if counts_only:
        return rows, {}
    sorted_rows = sorted(
        rows,
        key=lambda row: (
            row["priority"],
            -row["updated_at"].timestamp(),
            row["case_id"] or row["proposal_id"] or row["work_id"],
        ),
    )
    return sorted_rows, titles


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


def _matches(
    row,
    selected,
    view,
    *,
    status_filter=None,
    priority=None,
    next_action=None,
    requires_action=None,
    ts_sec=None,
):
    return (
        (selected == "all" or selected in row["source_channels"])
        and (
            view == "all"
            or view == "actionable"
            and row["requires_action"]
            or view == "waiting_others"
            and row["next_action"] == "wait_owner"
            or view == "waiting_system"
            and row["next_action"] == "wait_system"
        )
        and (status_filter is None or row["status"] == status_filter)
        and (priority is None or row["priority"] == priority)
        and (next_action is None or row["next_action"] == next_action)
        and (requires_action is None or row["requires_action"] is requires_action)
        and (ts_sec is None or row["updated_at"].timestamp() >= ts_sec)
    )


def _layer_proposal_ids(db, pid, proposal_ids, layer):
    if not proposal_ids:
        return set()
    p, r = Proposal, Revision
    stmt = (
        select(p.proposal_id)
        .join(
            r,
            (r.proposal_id == p.proposal_id)
            & r.project_id.is_not_distinct_from(p.project_id)
            & (r.revision == p.current_revision),
        )
        .where(p.project_id == pid, p.proposal_id.in_(proposal_ids))
    )
    if layer == "scenarios":
        stmt = stmt.where(
            r.impact_summary_json.contains('"ref": "scenario:')
            | r.files_json.contains('"file_path": "scenarios/', autoescape=True)
            | r.files_json.contains('"file_path":"scenarios/', autoescape=True)
        )
    else:
        prefix = "semantic_models" if layer == "semantic" else layer
        stmt = stmt.where(
            r.files_json.contains('"file_path": "' + prefix + "/", autoescape=True)
            | r.files_json.contains('"file_path":"' + prefix + "/", autoescape=True)
        )
    return set(db.scalars(stmt))


def _load_case_summaries(db, pid, case_ids):
    summaries = {}
    if not case_ids:
        return summaries
    for key, summary in db.execute(
        select(c.Link.case_id, c.Signal.redacted_summary)
        .join(c.Signal, (c.Signal.project_id == pid) & (c.Signal.signal_id == c.Link.signal_id))
        .where(
            c.Link.project_id == pid,
            c.Signal.project_id == pid,
            c.Link.case_id.in_(case_ids),
            c.Signal.redacted_summary.is_not(None),
            c.Signal.redacted_summary != "",
        )
        .order_by(c.Signal.created_at, c.Signal.signal_id)
    ):
        if key not in summaries:
            cleaned = _safe_title(summary)
            if cleaned:
                summaries[key] = cleaned
    return summaries


def _serialize_snapshot_row(row):
    serialized = dict(row)
    serialized.pop("_search_targets", None)
    updated = serialized["updated_at"]
    if isinstance(updated, datetime):
        serialized["updated_at"] = updated.isoformat().replace("+00:00", "Z")
    return serialized


def _page(
    db,
    pid,
    entries,
    *,
    known_proposal_titles=None,
    preloaded_summaries=None,
    verify_membership=True,
    uid=None,
    permissions=(),
    settings=None,
):
    # Membership is frozen in the snapshot token; deleted or foreign rows invalidate the page.
    # Titles are hydrated per page so business text never inflates or leaks through snapshot_id.
    if verify_membership:
        case_ids = {key for row in entries for key in row.get("case_ids", [])}
        proposal_ids = {row["proposal_id"] for row in entries if row["proposal_id"]}
        if case_ids:
            existing_cases = set(
                db.scalars(
                    select(c.Case.case_id).where(
                        c.Case.project_id == pid, c.Case.case_id.in_(case_ids)
                    )
                )
            )
            if existing_cases != case_ids:
                raise expired()
        proposal_titles = {}
        work_ids = {r["work_id"] for r in entries if not r["case_id"] and not r["proposal_id"]}
        if work_ids:
            current = {
                r["work_id"]: title
                for r, title in unlinked_rows(
                    db, pid, uid, permissions, ids=work_ids, settings=settings
                )
            }
            if current.keys() != work_ids:
                raise expired()
            proposal_titles.update(current)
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
            proposal_titles.update(found)
    else:
        proposal_titles = known_proposal_titles or {}

    need_summary_cases = {
        row["case_id"]
        for row in entries
        if row["case_id"] and not _safe_title(proposal_titles.get(row["proposal_id"]))
    }
    summaries = dict(preloaded_summaries) if preloaded_summaries else {}
    missing_summary_cases = need_summary_cases - summaries.keys()
    if missing_summary_cases:
        summaries.update(_load_case_summaries(db, pid, missing_summary_cases))
    return [
        {
            **row,
            "title": _inbox_title(
                proposal_titles.get(row["proposal_id"] or row.get("work_id")),
                summaries.get(row["case_id"]) if row["case_id"] else None,
                row["target_ref"],
                has_proposal=bool(row["proposal_id"]),
            ),
        }
        for row in entries
    ]


def _parse_status(raw: str | None) -> str | None:
    val = (raw or "").strip()
    if not val:
        return None
    if val.lower() == "pending_review":
        return "pending_review"
    upper = val.upper()
    if upper in _VALID_CASE_STATUSES:
        return upper
    raise AppError.invalid("INVALID_INBOX_FILTER", "无效的事项状态筛选参数")


def _parse_layer(raw: str | None) -> str | None:
    val = (raw or "").strip().lower()
    if not val:
        return None
    normalized = {"mapping": "mappings", "scenario": "scenarios"}.get(val, val)
    if normalized in _VALID_LAYERS:
        return normalized
    raise AppError.invalid("INVALID_INBOX_FILTER", "无效的资产层级筛选参数")


def _parse_priority(raw: str | None) -> str | None:
    val = (raw or "").strip().upper()
    if not val:
        return None
    if val in _VALID_PRIORITIES:
        return val
    raise AppError.invalid("INVALID_INBOX_FILTER", "无效的优先级筛选参数")


def _parse_next_action(raw: str | None) -> str | None:
    val = (raw or "").strip().lower()
    if not val:
        return None
    if val in _VALID_NEXT_ACTIONS:
        return val
    raise AppError.invalid("INVALID_INBOX_FILTER", "无效的下一步动作筛选参数")


def _parse_updated_since(raw: str | None) -> float | None:
    val = (raw or "").strip()
    if not val:
        return None
    try:
        if _NUMERIC_RE.fullmatch(val):
            num = float(val)
            if not math.isfinite(num):
                raise ValueError("non-finite")
            ts_sec = num / 1000.0 if abs(num) >= 100_000_000_000 else num
        else:
            dt = datetime.fromisoformat(val)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            ts_sec = dt.timestamp()
        if not math.isfinite(ts_sec) or ts_sec < 0 or ts_sec > _MAX_TIMESTAMP_SEC:
            raise ValueError("out-of-range")
        datetime.fromtimestamp(ts_sec, tz=UTC)
        return ts_sec
    except (OverflowError, OSError, ValueError) as exc:
        raise AppError.invalid("INVALID_INBOX_FILTER", "updated_since 时间参数无效") from exc


def _counts(rows):
    outstanding = [r for r in rows if r["status"] != "VERIFIED_RESOLVED"]
    return dict(
        actionable_total=sum(r["requires_action"] for r in rows),
        by_stage=dict(Counter(r["stage"] for r in rows)),
        outstanding_total=len(outstanding),
        by_source=dict(Counter(label for row in outstanding for label in row["source_channels"])),
    )


@contextmanager
def _read_synced(engine, project_id, uid):
    with read_snapshot(engine) as db:
        c.authorize(db, project_id, uid)
        if not c._has_pending_sync(db, project_id):
            yield db
            return
    with create_session_factory(engine).begin() as write_db:
        c.synchronize(write_db, project_id, uid)
    with read_snapshot(engine) as db:
        c.authorize(db, project_id, uid)
        yield db


class InboxSummary(BaseModel):
    actionable_total: int
    outstanding_total: int
    by_stage: dict[str, int]
    by_source: dict[str, int]


@router.get("/inbox/summary")
def inbox_summary(request: Request, project_id: str) -> ApiEnvelope[InboxSummary]:
    """Same scope and counts as /inbox without serializing pages, titles or snapshots."""
    actor = authorized(request, project_id)
    uid = actor.user.user_id
    permissions = get_project_effective_permissions(actor, project_id)
    with _read_synced(request.app.state.engine, project_id, uid) as db:
        rows, _ = _snapshot(
            db, project_id, uid, permissions, counts_only=True, settings=request.app.state.settings
        )
        return reply(request, InboxSummary(**_counts(rows)))


def _build_initial_page(
    db,
    *,
    project_id: str,
    uid: str,
    selected: str,
    view: str,
    status_filter: str | None,
    normalized_layer: str | None,
    term: str,
    priority_filter: str | None,
    next_action_filter: str | None,
    requires_action: bool | None,
    ts_sec: float | None,
    stage: Stage | None,
    permissions: list[str],
    use_pending_metric: bool,
    binding: dict,
    key: bytes,
    page: int,
    page_size: int,
    settings=None,
):
    cutoff = time()
    rows, proposal_titles = _snapshot(db, project_id, uid, permissions, settings=settings)
    matches = [
        r
        for r in rows
        if (stage is None or r["stage"] == stage)
        and _matches(
            r,
            selected,
            view,
            status_filter=status_filter,
            priority=priority_filter,
            next_action=next_action_filter,
            requires_action=requires_action,
            ts_sec=ts_sec,
        )
    ]
    if normalized_layer:
        layer_pids = _layer_proposal_ids(
            db,
            project_id,
            {r["proposal_id"] for r in matches if r["proposal_id"]},
            normalized_layer,
        )
        matches = [
            r
            for r in matches
            if (
                r["proposal_id"] in layer_pids
                if r["proposal_id"]
                else _TARGET_LAYER.get((r["target_ref"] or "").partition(":")[0])
                == normalized_layer
            )
        ]
    preloaded_summaries = None
    if term or use_pending_metric:
        need_summary_cases = {
            r["case_id"]
            for r in matches
            if r["case_id"] and not _safe_title(proposal_titles.get(r["proposal_id"]))
        }
        preloaded_summaries = _load_case_summaries(db, project_id, need_summary_cases)
        filtered = []
        for r in matches:
            title = _inbox_title(
                proposal_titles.get(r["proposal_id"] or r.get("work_id")),
                preloaded_summaries.get(r["case_id"]) if r["case_id"] else None,
                r["target_ref"],
                has_proposal=bool(r["proposal_id"]),
            )
            if use_pending_metric and not _PENDING_METRIC_RE.search(
                f"{r['target_ref'] or ''} {title}"
            ):
                continue
            if term and not any(
                term in (v or "").lower()
                for v in (
                    title,
                    r["target_ref"],
                    r["proposal_id"],
                    r.get("work_id"),
                    *r.get("case_ids", []),
                    *r.get("_search_targets", []),
                )
            ):
                continue
            filtered.append(r)
        matches = filtered

    payload = dict(
        binding=binding,
        cutoff_ts=cutoff,
        exp=cutoff + 300,
        **_counts(rows),
        matched_total=len(matches),
        rows=[_serialize_snapshot_row(r) for r in matches[:500]],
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
        db,
        project_id,
        payload["rows"][(page - 1) * page_size : page * page_size],
        known_proposal_titles=proposal_titles,
        preloaded_summaries=preloaded_summaries,
        verify_membership=False,
    )
    return payload, snapshot_id, page_rows


@router.get("/inbox")
def inbox(
    request: Request,
    project_id: str,
    view: Literal["actionable", "waiting_others", "waiting_system", "all"] = "all",
    stage: Stage | None = None,
    source: str | None = None,
    channel: str | None = None,
    status: str | None = None,
    layer: str | None = None,
    search: str | None = None,
    keyword: str | None = None,
    priority: str | None = None,
    next_action: str | None = None,
    requires_action: bool | None = None,
    updated_since: str | None = None,
    pending_metric: bool | None = None,
    snapshot_id: str | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
) -> ApiEnvelope[InboxPageData]:
    actor = authorized(request, project_id)
    uid = actor.user.user_id
    permissions = get_project_effective_permissions(actor, project_id)
    engine = request.app.state.engine
    selected = (source or "").strip() or (channel or "").strip() or "all"
    status_filter = _parse_status(status)
    normalized_layer = _parse_layer(layer)
    priority_filter = _parse_priority(priority)
    next_action_filter = _parse_next_action(next_action)
    term = ((keyword or "").strip() or (search or "").strip()).lower()
    ts_sec = _parse_updated_since(updated_since)
    use_pending_metric = bool(pending_metric)

    binding = dict(
        project_id=project_id, user_id=uid, view=view, source_filter=selected, page_size=page_size
    )
    filter_payload = {
        "permissions": sorted(permissions),
        "stage": stage,
        "status": status_filter,
        "layer": normalized_layer,
        "search": term or None,
        "priority": priority_filter,
        "next_action": next_action_filter,
        "requires_action": requires_action,
        "updated_since": ts_sec,
        "pending_metric": True if use_pending_metric else None,
    }
    if any(v is not None for v in filter_payload.values()):
        binding["filters"] = hashlib.sha256(
            json.dumps(filter_payload, sort_keys=True).encode()
        ).hexdigest()[:16]

    key = hmac.digest(
        request.app.state.settings.auth_secret_key.encode(), b"semantica/inbox/v2", "sha256"
    )
    if page > 1 and snapshot_id is None:
        raise expired()

    if snapshot_id is not None:
        payload = _decode(snapshot_id, key, binding)
        with read_snapshot(engine) as db:
            c.authorize(db, project_id, uid)
            page_rows = _page(
                db,
                project_id,
                payload["rows"][(page - 1) * page_size : page * page_size],
                uid=uid,
                permissions=permissions,
                settings=request.app.state.settings,
            )
    else:
        build_kwargs = dict(
            project_id=project_id,
            uid=uid,
            selected=selected,
            stage=stage,
            permissions=permissions,
            view=view,
            status_filter=status_filter,
            normalized_layer=normalized_layer,
            term=term,
            priority_filter=priority_filter,
            next_action_filter=next_action_filter,
            requires_action=requires_action,
            ts_sec=ts_sec,
            use_pending_metric=use_pending_metric,
            binding=binding,
            key=key,
            page=page,
            page_size=page_size,
            settings=request.app.state.settings,
        )
        with _read_synced(engine, project_id, uid) as db:
            payload, snapshot_id, page_rows = _build_initial_page(db, **build_kwargs)

    total = len(payload["rows"])
    return reply(
        request,
        InboxPageData(
            items=page_rows,
            page=page,
            page_size=page_size,
            total=total,
            matched_total=payload["matched_total"],
            snapshot_total=total,
            total_pages=ceil(total / page_size),
            actionable_total=payload["actionable_total"],
            by_stage=payload["by_stage"],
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
            current_effective_proposals(db, project_id, [proposal.proposal_id])
            if proposal
            else set()
        )
        build_state = (
            build_states(db, project_id, [proposal]).get(proposal.build_job_id)
            if proposal
            else None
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
            build_state=build_state,
            permissions=get_project_effective_permissions(actor, project_id),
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
