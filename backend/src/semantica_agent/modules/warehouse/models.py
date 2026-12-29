"""ORM models for Zone B DTB pull configuration and durable batch state."""

from datetime import datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    Double,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    true,
)
from sqlalchemy.orm import Mapped, mapped_column

from semantica_agent.db.base import Base


def _required_reference(target: str) -> Mapped[str]:
    return mapped_column(String(64), ForeignKey(target, ondelete="CASCADE"), nullable=False)


class DtbPullConfig(Base):
    """Per-project schedule, catalog scope whitelist, and feature flags for DTB pulls."""

    __tablename__ = "dtb_pull_configs"

    max_table_drop_ratio: Mapped[float] = mapped_column(Double, server_default="0.10")
    max_column_drop_ratio: Mapped[float] = mapped_column(Double, server_default="0.15")
    max_single_table_column_drop_ratio: Mapped[float] = mapped_column(Double, server_default="0.50")
    auto_deliver_and_publish: Mapped[bool] = mapped_column(server_default=true())
    current_batch_id: Mapped[str | None] = mapped_column(String(64))
    scope_epoch: Mapped[int] = mapped_column(server_default="1")

    project_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("projects.project_id", ondelete="CASCADE"),
        primary_key=True,
    )
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    baseline_pending: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    max_deletions: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_scheduled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    approved_scope_hash: Mapped[str | None] = mapped_column(String(64))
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
        Index("uq_dtb_pull_batches_project_batch", "project_id", "batch_id", unique=True),
        Index("ix_dtb_pull_batches_project_created", "project_id", "created_at"),
        Index("ix_dtb_pull_batches_project_status", "project_id", "status"),
    )

    batch_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = _required_reference("projects.project_id")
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
    execution_id: Mapped[str | None] = mapped_column(String(32))
    execution_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    manifest_json: Mapped[str | None] = mapped_column(Text)
    manifest_sha256: Mapped[str | None] = mapped_column(String(64))
    changes_json: Mapped[str | None] = mapped_column(Text)
    build_job_id: Mapped[str | None] = mapped_column(String(64))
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
    project_id: Mapped[str] = _required_reference("projects.project_id")
    batch_id: Mapped[str] = _required_reference("dtb_pull_batches.batch_id")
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
    lineage_collected: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    lineage_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    etl_ast_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    raw_static_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    b2_lineage_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    b3_etl_sql: Mapped[str] = mapped_column(Text, nullable=False, default="")
    lineage_diagnostics_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ZoneBTaskSnapshot(Base):
    """Immutable per-batch parsed ETL task snapshot keyed by source/project/task_id/version."""

    __tablename__ = "zone_b_task_snapshots"
    __table_args__ = (
        UniqueConstraint(
            "batch_id",
            "task_identity_key",
            name="uq_zone_b_batch_task_identity",
        ),
        Index("ix_zone_b_task_snapshots_project_batch", "project_id", "batch_id"),
    )

    snapshot_task_id: Mapped[str] = mapped_column(String(40), primary_key=True)
    project_id: Mapped[str] = _required_reference("projects.project_id")
    batch_id: Mapped[str] = _required_reference("dtb_pull_batches.batch_id")
    source_system: Mapped[str] = mapped_column(String(64), nullable=False, default="dtb")
    source_project_name: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    task_id: Mapped[str] = mapped_column(String(128), nullable=False)
    version_id: Mapped[str] = mapped_column(String(64), nullable=False, default="1")
    task_identity_key: Mapped[str] = mapped_column(String(384), nullable=False)
    task_name: Mapped[str] = mapped_column(String(256), nullable=False, default="")
    task_type: Mapped[str] = mapped_column(String(32), nullable=False, default="unknown")
    dialect: Mapped[str] = mapped_column(String(32), nullable=False, default="unknown")
    parse_status: Mapped[str] = mapped_column(String(24), nullable=False, default="unknown")
    output_table_raw: Mapped[str | None] = mapped_column(String(384), nullable=True)
    output_table_fqn: Mapped[str | None] = mapped_column(String(384), nullable=True)
    upstream_task_ids_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    resolved_variables_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    unresolved_variables_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    temp_views_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    b3_statements_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    b3_redacted_sql: Mapped[str] = mapped_column(Text, nullable=False, default="")
    diagnostics_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    raw_static_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    etl_ast_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    modified_time_raw: Mapped[str | None] = mapped_column(String(64), nullable=True)
    schedule_cron: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ZoneBLineageEdge(Base):
    """Immutable per-batch directed B2 table/column edge with provenance & non-proof flags."""

    __tablename__ = "zone_b_lineage_edges"
    __table_args__ = (
        Index("ix_zone_b_lineage_edges_project_batch", "project_id", "batch_id"),
        Index(
            "ix_zone_b_lineage_edges_target",
            "project_id",
            "batch_id",
            "target_table_fqn",
        ),
        Index(
            "ix_zone_b_lineage_edges_source",
            "project_id",
            "batch_id",
            "source_table_fqn",
        ),
    )

    edge_id: Mapped[str] = mapped_column(String(40), primary_key=True)
    project_id: Mapped[str] = _required_reference("projects.project_id")
    batch_id: Mapped[str] = _required_reference("dtb_pull_batches.batch_id")
    snapshot_task_id: Mapped[str | None] = mapped_column(
        String(40),
        ForeignKey("zone_b_task_snapshots.snapshot_task_id", ondelete="CASCADE"),
        nullable=True,
    )
    edge_level: Mapped[str] = mapped_column(String(16), nullable=False)
    evidence_source: Mapped[str] = mapped_column(String(32), nullable=False)
    source_raw_ref: Mapped[str] = mapped_column(String(384), nullable=False)
    source_table_fqn: Mapped[str | None] = mapped_column(String(384), nullable=True)
    source_column: Mapped[str | None] = mapped_column(String(128), nullable=True)
    target_raw_ref: Mapped[str] = mapped_column(String(384), nullable=False)
    target_table_fqn: Mapped[str | None] = mapped_column(String(384), nullable=True)
    target_column: Mapped[str | None] = mapped_column(String(128), nullable=True)
    expression_redacted: Mapped[str | None] = mapped_column(Text, nullable=True)
    parse_status: Mapped[str] = mapped_column(String(24), nullable=False, default="parsed")
    source_resolution_status: Mapped[str] = mapped_column(
        String(24), nullable=False, default="unresolved"
    )
    target_resolution_status: Mapped[str] = mapped_column(
        String(24), nullable=False, default="unresolved"
    )
    resolution_warning: Mapped[str | None] = mapped_column(Text, nullable=True)
    statement_index: Mapped[int | None] = mapped_column(Integer, nullable=True)
    proves_join_key_uniqueness: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    proves_synonym_field: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    proves_online_join: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
