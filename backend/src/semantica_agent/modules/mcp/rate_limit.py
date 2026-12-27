"""Shared MCP feedback admission under the project lock."""

import re
from collections import deque
from datetime import timedelta
from threading import Lock
from time import monotonic

from sqlalchemy import func, select

from semantica_agent.core.errors import AppError
from semantica_agent.modules.distillation.evolution_models import ProjectDailyBudget
from semantica_agent.modules.distillation.evolution_policy import _available, _daily_limit
from semantica_agent.modules.distillation.feedback import Feedback, Mention, checked, digest
from semantica_agent.modules.iam.usecases import _utc_now
from semantica_agent.modules.jobs.models import BackgroundJob

GATEWAY_LIMIT = 60
SOURCE_LIMIT = 20
WINDOW = 60
_lock = Lock()


def gateway(state, uid, *, contribution=False):
    code = "FEEDBACK_RATE_LIMITED" if contribution else "GAP_RATE_LIMITED"
    with _lock:
        now = monotonic()
        windows = getattr(state, "gap_windows", None)
        if windows is None:
            windows = state.gap_windows = {}
        if len(windows) >= 4096:
            for key in [k for k, q in windows.items() if q[-1] <= now - WINDOW]:
                del windows[key]
            if uid not in windows and len(windows) >= 4096:
                raise AppError(status_code=429, code=code, message="请稍后重试")
        hits = windows.setdefault(uid, deque())
        while hits and hits[0] <= now - WINDOW:
            hits.popleft()
        if len(hits) >= GATEWAY_LIMIT:
            raise AppError(status_code=429, code=code, message="请稍后重试")
        hits.append(now)


def _topic(question, concepts):
    def normalize(value):
        return re.sub(r"[\s，。？！,.?!]+", "", value.casefold())

    return digest(
        normalize(checked(question, multiline=True)),
        sorted({normalize(checked(c, 120)) for c in concepts}),
    )


def admit(db, ctx, target, args, *, contribution=False):
    from semantica_agent.modules.distillation.feedback_receipts import _mcp_sources

    since = _utc_now() - timedelta(seconds=WINDOW)
    pid = ctx.project_id
    recent = (
        select(Mention)
        .join(Feedback)
        .where(
            Feedback.project_id == pid,
            Feedback.channel.in_(("gaps", "correction")),
            Mention.created_at > since,
        )
    )
    if (
        db.scalar(
            recent.where(Mention.user_id == ctx.user_id, _mcp_sources()).with_only_columns(
                func.count(Mention.fingerprint)
            )
        )
        >= SOURCE_LIMIT
    ):
        # Only register() knows the normalized replay fingerprint. Reject new
        # writes before commit, but let an existing receipt through at capacity.
        return "FEEDBACK_RATE_LIMITED" if contribution else "GAP_SOURCE_QUOTA"
    if target and not contribution:
        topic = _topic(args["user_question"], args["missing_concepts"])
        prior = db.scalars(
            recent.where(
                Feedback.channel == "gaps",
                Mention.auto_draft_triggered.is_(True),
                Feedback.release_id == ctx.release_id,
                Feedback.details["target_entity_ref"].as_string() == target,
            ).with_only_columns(Mention.fields)
        )
        if any(_topic(m["question"], m["missing_concepts"]) == topic for m in prior):
            return "CASE_COALESCED"
    limit, day = _daily_limit(db, pid, lock_policy=False)
    row = db.get(ProjectDailyBudget, (pid, day), populate_existing=True)
    if _available(row, limit, False) <= 0:
        return "BUDGET_EXHAUSTED"
    return None


def defer(db, row, receipt, reason):
    if receipt.registration_kind == "replayed":
        return
    if reason in {"GAP_SOURCE_QUOTA", "FEEDBACK_RATE_LIMITED"}:
        raise AppError(status_code=429, code=reason, message="本项目登记过于频繁")
    # Feedback has a mandatory job FK. Fence the newly registered outbox before
    # root commit so neither the fast path nor a periodic scan can dispatch it.
    if reason and receipt.auto_draft_triggered:
        db.flush()
        job = db.get(BackgroundJob, row.job_id)
        if (
            job.state != "pending_dispatch"
            or job.project_id != row.project_id
            or job.kind != "feedback.draft"
        ):
            raise AppError.conflict("FEEDBACK_CHANGED", "请重新登记")
        job.state = "failed"
        job.error_code = reason
        row.status = "BUDGET_EXHAUSTED" if reason == "BUDGET_EXHAUSTED" else "UNRESOLVED"
        mention = db.scalar(
            select(Mention).filter_by(receipt_id=receipt.receipt_id, item_id=row.item_id)
        )
        mention.auto_draft_triggered = receipt.auto_draft_triggered = False
