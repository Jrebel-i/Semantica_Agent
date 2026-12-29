"""Human decisions on migration runs without a file candidate."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator
from sqlalchemy import and_, event, or_, select
from sqlalchemy.orm import Session

from semantica_agent.modules.documents.parser import ParsedLine, scan_sensitive_content

from .evidence_ledger import Evidence, Run, _record
from .synthesis_records import Operation

ReviewKind = Literal["conflict", "evidence"]
Decision = Literal["supplement", "keep"]
BlockerKind = Literal[
    "evidence", "conflict", "dependency", "technical", "budget", "authorization", "stale"
]


def set_run_blocker(run: Run, *, kind: BlockerKind, code: str, message: str, details=None):
    run.phase = "blocked"
    run.blocker_kind = kind
    run.blocker_code = code
    run.blocker = message[:256]
    run.blocker_details = details


def clear_run_blocker(run: Run):
    run.blocker_kind = run.blocker_code = run.blocker = run.blocker_details = None


@event.listens_for(Session, "do_orm_execute")
def _include_projected_blocker_kind(state):
    """Keep the inbox and grouped task projections keyed by the persisted kind."""
    if not state.is_select or state.bind_mapper is not Run.__mapper__:
        return
    statement = state.statement
    columns = {column["name"] for column in statement.column_descriptions}
    if columns == {"task_id", "phase", "source", "proposal_id", "blocker", "amount"}:
        statement = statement.group_by(Run.blocker_kind)
    elif columns != {"run_id", "source", "target", "phase", "blocker", "proposal_id", "updated_at"}:
        return
    state.statement = statement.add_columns(Run.blocker_kind)


def pending_migration_review():
    """Keep technical failures outside the business queue, including historical rows."""
    return and_(
        Run.source == "migration",
        Run.phase == "blocked",
        Run.proposal_id.is_(None),
        Run.blocker_kind.in_(("conflict", "evidence", "dependency")),
    )


def migration_review_kind(run) -> ReviewKind | None:
    if run.source != "migration" or run.phase != "blocked" or run.proposal_id:
        return None
    kind = run.blocker_kind
    if kind == "conflict":
        return "conflict"
    if kind in ("evidence", "dependency"):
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
    from semantica_agent.modules.builds.models import CurrentRelease
    from semantica_agent.modules.builds.policy import iter_published_summaries

    from .evolution.verification import _published
    from .models import DistillationProposal as Proposal

    if not proposal_ids:
        return {}
    statuses = db.execute(
        select(
            Proposal.proposal_id,
            Proposal.status,
            Proposal.commit_status,
            Proposal.committed_revision,
        ).where(Proposal.project_id == pid, Proposal.proposal_id.in_(proposal_ids))
    )
    outcomes = {}
    file_revisions = {}
    evidence_only_ids = set()
    for key, status, commit, committed_revision in statuses:
        if status == "approved" and commit == "committed":
            file_revisions[key] = committed_revision
            outcomes[key] = "committed"
        elif status == "approved" and commit == "evidence_only":
            evidence_only_ids.add(key)
            outcomes[key] = "committed"
        elif status == "approved" and commit in ("conflict", "failed", "needs_reconcile"):
            outcomes[key] = "commit_failed"
        else:
            outcomes[key] = status
    if file_revisions or evidence_only_ids:
        current = db.get(CurrentRelease, pid)
        if not current:
            return outcomes
        if file_revisions:
            for build, summary in iter_published_summaries(db, pid, release_id=current.release_id):
                view = summary.delivery
                if view.get("project_id") == pid and view.get("c_commit") == build.c_commit:
                    approvals = summary.approval_keys or ()
                    for key, revision in file_revisions.items():
                        if (key, revision) in approvals:
                            outcomes[key] = "published"
        remaining = {
            key for key in (*file_revisions, *evidence_only_ids) if outcomes[key] == "committed"
        }
        if remaining:
            delivered = _published(
                db,
                pid,
                release_id=current.release_id,
                proposal_id=next(iter(remaining)) if len(remaining) == 1 else None,
            )
            for key in delivered.intersection(remaining):
                outcomes[key] = "published"
    return outcomes


def migration_outcome(run, proposals):
    if run.phase == "merged" and run.proposal_id:
        return proposals.get(run.proposal_id, "merged")
    return migration_review_kind(run) or run.phase
