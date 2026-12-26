"""ORM models for S11 human review queue, revisions, and decisions."""

from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from semantica_agent.db.base import Base


class DistillationProposal(Base):
    """Human review proposal record bound to a project and its current revision."""

    __tablename__ = "distillation_proposals"
    __table_args__ = (
        Index(
            "uq_distillation_proposals_project_proposal", "project_id", "proposal_id", unique=True
        ),
    )

    proposal_id: Mapped[str] = mapped_column(String(40), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="pending_review")
    current_revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    title: Mapped[str] = mapped_column(String(256), nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False, default="")
    linked_draft_id: Mapped[str | None] = mapped_column(String(40), nullable=True)
    evidence_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    evidence_refs_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    field_pairs_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    affected_metrics_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    ambiguous_candidates_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    clarifications_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    created_by_user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    created_by_username: Mapped[str] = mapped_column(String(128), nullable=False)
    approved_revision: Mapped[int | None] = mapped_column(Integer, nullable=True)
    approved_by_user_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    approved_by_username: Mapped[str | None] = mapped_column(String(128), nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    rejected_revision: Mapped[int | None] = mapped_column(Integer, nullable=True)
    rejected_by_user_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    rejected_by_username: Mapped[str | None] = mapped_column(String(128), nullable=True)
    rejected_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    rejected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    commit_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    committed_sha: Mapped[str | None] = mapped_column(String(64), nullable=True)
    committed_revision: Mapped[int | None] = mapped_column(Integer, nullable=True)
    committed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    commit_job_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    build_job_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    commit_error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    commit_error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    commit_conflict_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class DistillationRevision(Base):
    """Immutable revision snapshot containing canonical multi-file diffs and manifest hashes."""

    __tablename__ = "distillation_revisions"
    __table_args__ = (
        UniqueConstraint("proposal_id", "revision", name="uq_distillation_revision_num"),
        Index(
            "uq_distillation_revisions_proj_prop_rev_id",
            "project_id",
            "proposal_id",
            "revision_id",
            unique=True,
        ),
        Index(
            "uq_distillation_revisions_proj_prop_num_id",
            "project_id",
            "proposal_id",
            "revision",
            "revision_id",
            unique=True,
        ),
    )

    revision_id: Mapped[str] = mapped_column(String(40), primary_key=True)
    proposal_id: Mapped[str] = mapped_column(
        String(40),
        ForeignKey("distillation_proposals.proposal_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    project_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    manifest_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    manifest_version: Mapped[str] = mapped_column(String(16), nullable=False, default="v1")
    base_c_commit: Mapped[str | None] = mapped_column(String(64), nullable=True)
    a_snapshot_ref: Mapped[str | None] = mapped_column(String(128), nullable=True)
    b_snapshot_ref: Mapped[str | None] = mapped_column(String(128), nullable=True)
    config_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    base_commits_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    files_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    evidence_refs_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    evidence_items_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    evidence_sha256: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    pending_items_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    conflicts_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    impact_summary_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    field_pairs_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    ambiguous_candidates_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    clarifications_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    decision_rationale: Mapped[str] = mapped_column(Text, nullable=False, default="")
    summary_note: Mapped[str] = mapped_column(Text, nullable=False, default="")
    edited_by_user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    edited_by_username: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class DistillationDecision(Base):
    """Append-only review decision history across revisions (approve / reject / reopen)."""

    __tablename__ = "distillation_decisions"
    __table_args__ = (
        Index(
            "uq_distillation_decisions_proj_prop_num_id",
            "project_id",
            "proposal_id",
            "revision",
            "decision_id",
            unique=True,
        ),
    )

    decision_id: Mapped[str] = mapped_column(String(40), primary_key=True)
    proposal_id: Mapped[str] = mapped_column(
        String(40),
        ForeignKey("distillation_proposals.proposal_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    project_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    action: Mapped[str] = mapped_column(String(24), nullable=False)
    reviewer_user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    reviewer_username: Mapped[str] = mapped_column(String(128), nullable=False)
    comment: Mapped[str] = mapped_column(Text, nullable=False, default="")
    manifest_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    manifest_version: Mapped[str] = mapped_column(String(16), nullable=False, default="v1")
    evidence_sha256: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    base_c_commit: Mapped[str | None] = mapped_column(String(64), nullable=True)
    base_commits_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
