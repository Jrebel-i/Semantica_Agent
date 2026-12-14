"""ORM models for Zone B DTB pull configuration and durable batch state."""

from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from semantica_agent.db.base import Base


class DtbPullConfig(Base):
    """Per-project schedule, catalog scope whitelist, and feature flags for DTB pulls."""

    __tablename__ = "dtb_pull_configs"

    project_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("projects.project_id", ondelete="CASCADE"),
        primary_key=True,
    )
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    cron_expr: Mapped[str] = mapped_column(String(64), nullable=False, default="0 2 * * *")
    timezone: Mapped[str] = mapped_column(String(64), nullable=False, default="UTC")
    catalog_whitelist_json: Mapped[str] = mapped_column(Text, nullable=False, default='["hive"]')
    include_lineage: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    sync_dim_index: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    dim_index_source: Mapped[str | None] = mapped_column(String(128), nullable=True)
    scope_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    updated_by_user_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class DtbPullBatch(Base):
    """Durable batch ledger supporting restart-safe polling resumption & integrity gating."""

    __tablename__ = "dtb_pull_batches"
    __table_args__ = (
        Index("ix_dtb_pull_batches_project_created", "project_id", "created_at"),
        Index("ix_dtb_pull_batches_project_status", "project_id", "status"),
    )

    batch_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("projects.project_id", ondelete="CASCADE"),
        nullable=False,
    )
    trigger_mode: Mapped[str] = mapped_column(String(16), nullable=False)
    triggered_by_user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    current_stage: Mapped[str] = mapped_column(String(32), nullable=False)
    failure_stage: Mapped[str | None] = mapped_column(String(32), nullable=True)
    failure_category: Mapped[str | None] = mapped_column(String(48), nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    scope_snapshot_json: Mapped[str] = mapped_column(Text, nullable=False)
    scope_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    scope_changed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    deletion_inference_allowed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    table_query_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    task_query_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    table_row_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    table_expected_total: Mapped[int | None] = mapped_column(Integer, nullable=True)
    table_pages_received: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    table_pages_expected: Mapped[int | None] = mapped_column(Integer, nullable=True)
    task_row_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    task_expected_total: Mapped[int | None] = mapped_column(Integer, nullable=True)
    task_pages_received: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    task_pages_expected: Mapped[int | None] = mapped_column(Integer, nullable=True)
    table_artifact_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    table_artifact_bytes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    task_artifact_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    task_artifact_bytes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    changed_table_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    table_fqns_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    raw_tables_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    raw_tasks_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    integrity_checks_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    snapshot_status: Mapped[str] = mapped_column(String(24), nullable=False, default="not_staged")
    build_status: Mapped[str] = mapped_column(String(24), nullable=False, default="not_triggered")
    deadline_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ZoneBTableSnapshot(Base):
    """Immutable per-batch single-table schema, partition, policy, and diagnostic snapshot."""

    __tablename__ = "zone_b_table_snapshots"
    __table_args__ = (
        UniqueConstraint("batch_id", "table_fqn", name="uq_zone_b_batch_table_fqn"),
        Index("ix_zone_b_table_snapshots_project_batch_fqn", "project_id", "batch_id", "table_fqn"),
    )

    snapshot_table_id: Mapped[str] = mapped_column(String(40), primary_key=True)
    project_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("projects.project_id", ondelete="CASCADE"),
        nullable=False,
    )
    batch_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("dtb_pull_batches.batch_id", ondelete="CASCADE"),
        nullable=False,
    )
    previous_batch_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    catalog_name: Mapped[str] = mapped_column(String(128), nullable=False)
    database_name: Mapped[str] = mapped_column(String(128), nullable=False)
    table_name: Mapped[str] = mapped_column(String(128), nullable=False)
    table_fqn: Mapped[str] = mapped_column(String(384), nullable=False)
    table_layer: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    table_comment: Mapped[str] = mapped_column(Text, nullable=False, default="")
    output_task_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    query_policy: Mapped[str] = mapped_column(String(24), nullable=False)
    policy_reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    policy_evidence_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    columns_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    partition_columns_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    unknown_seq_columns_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    grain_candidates_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    field_diffs_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    diagnostics_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    b1_ossie_yaml: Mapped[str] = mapped_column(Text, nullable=False)
    b1_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    schema_core_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    schema_meta_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    cross_table_candidates_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
