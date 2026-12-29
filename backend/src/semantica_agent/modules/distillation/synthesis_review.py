"""Human decisions on migration runs without a file candidate."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator
from sqlalchemy import and_, or_, select

from semantica_agent.modules.documents.parser import ParsedLine, scan_sensitive_content

from .evidence_ledger import Evidence, Run, _record
from .synthesis_records import Operation

ReviewKind = Literal["conflict", "evidence"]
Decision = Literal["supplement", "keep"]
_CONFLICT = (
    "业务分歧",
    "口径冲突",
    "业务冲突",
    "口径存在业务分歧",
    "公式口径存在业务分歧",
    "[METRIC_CONFLICT]",
    "[GRAIN_CONFLICT]",
    "[VARIANT_CONFLICT]",
    "METRIC_CONFLICT",
    "同名或同标识指标口径不同",
    "同一业务变体待绑定定义不一致",
    "同一指标标识缺少一致的物理绑定或口径",
)
_EVIDENCE = (
    "无适用证据",
    "没有待提取的可用证据",
    "仍有来源或规则待核实",
    "证据不足",
    "缺少证据",
    "待补证",
    "适用范围不明",
    "目标显示名称需要人工核对",
    "同提案其他目标的显示名称需要人工核对",
    "依赖指标存在阻断项",
    "原文依据存在阻断项",
    "依赖指标存在多个同义定义",
    "指标依赖的有效期缺失或有歧义",
    "场景引用多个时期的同名指标",
    "场景指标缺失、歧义或尚未归属本体",
    "场景须有真实归属本体",
    "业务域命中多个本体",
    "目标归属概念不唯一",
    "公式缺少数仓项目或原文依据",
    "无法核实聚合公式依赖",
    "物理字段或执行条件未核实",
    "逻辑字段或映射归属有歧义",
    "[AGGREGATE_OWNER_UNPROVEN]",
)


def pending_migration_review():
    """Keep technical failures outside the business queue, including historical rows."""
    return and_(
        Run.source == "migration",
        Run.phase == "blocked",
        Run.proposal_id.is_(None),
        or_(*(Run.blocker.startswith(text, autoescape=True) for text in _CONFLICT + _EVIDENCE)),
    )


def migration_review_kind(run) -> ReviewKind | None:
    if run.source != "migration" or run.phase != "blocked" or run.proposal_id:
        return None
    reason = run.blocker or ""
    if reason.startswith(_CONFLICT):
        return "conflict"
    if reason.startswith(_EVIDENCE):
        return "evidence"
    return None


class MigrationDecision(BaseModel):
    decision: Decision
    reason: str = Field(min_length=1, max_length=1024)

    @field_validator("reason")
    @classmethod
    def validate_reason(cls, value):
        lines = [ParsedLine(i, text, "review") for i, text in enumerate(value.splitlines(), 1)]
        if not value.strip() or scan_sensitive_content(lines):
            raise ValueError("请填写处理依据并移除敏感信息")
        return value.strip()


class MigrationReviewRecord(MigrationDecision):
    user_id: str
    version: int
    created_at: datetime
    blocker: str


def review_history(db, runs):
    histories = {run.run_id: [] for run in runs if run.source == "migration"}
    if histories:
        records = db.execute(
            select(Operation.run_id, Operation.result)
            .where(Operation.run_id.in_(histories), Operation.action.in_(("keep", "supplement")))
            .order_by(Operation.expected_version.desc())
        )
        for key, result in records:
            histories[key].append(result["review"])
    return histories


def review_hint(db, run):
    if run.source != "migration":
        return None
    receipt = db.scalar(
        select(Operation)
        .filter_by(run_id=run.run_id, action="supplement")
        .order_by(Operation.expected_version.desc())
        .limit(1)
    )
    return receipt.result["review"]["reason"] if receipt else None


def reopen_evidence(db, run, user_id):
    """Earlier rule sets stay in the ledger. Exclusions and quarantines remain intact."""
    for row in db.scalars(
        select(Evidence).where(
            Evidence.run_id == run.run_id,
            Evidence.required.is_(True),
            Evidence.status.not_in(("EXCLUDED", "QUARANTINED")),
        )
    ):
        row.status, row.rules, row.reason = "PENDING", [], "已收到补证，等待重新核实原文"
        _record(db, run, row, user_id)


def requires_migration_review(db, project_id, proposal_id):
    # Reanalysis always requires manual review under verified_migration.
    return (
        db.scalar(
            select(Operation.id)
            .join(Run, Run.run_id == Operation.run_id)
            .where(
                Run.project_id == project_id,
                Run.proposal_id == proposal_id,
                or_(
                    Operation.action.in_(("supplement", "exclude")),
                    Operation.result["manual_review"].as_boolean().is_(True),
                ),
            )
            .limit(1)
        )
        is not None
    )


def proposal_outcomes(db, pid, proposal_ids):
    from .evolution.verification import _published
    from .models import DistillationProposal as Proposal

    if not proposal_ids:
        return {}
    statuses = db.execute(
        select(Proposal.proposal_id, Proposal.status, Proposal.commit_status).where(
            Proposal.project_id == pid, Proposal.proposal_id.in_(proposal_ids)
        )
    )
    outcomes = {}
    for key, status, commit in statuses:
        if status == "approved" and commit in ("committed", "evidence_only"):
            outcomes[key] = "committed"
        elif status == "approved" and commit in ("conflict", "failed"):
            outcomes[key] = "commit_failed"
        else:
            outcomes[key] = status
    if "committed" in outcomes.values():
        delivered = _published(
            db, pid, proposal_id=next(iter(outcomes)) if len(outcomes) == 1 else None
        )
        for key in delivered.intersection(outcomes):
            if outcomes[key] == "committed":
                outcomes[key] = "published"
    return outcomes


def migration_outcome(run, proposals):
    if run.phase == "merged" and run.proposal_id:
        return proposals.get(run.proposal_id, "merged")
    return migration_review_kind(run) or run.phase
