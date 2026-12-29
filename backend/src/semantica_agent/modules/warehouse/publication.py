"""Immutable B input, verified delivery and hand-off to S07."""

import hashlib
import json
import logging
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from sqlalchemy import JSON, cast, func, select, update
from sqlalchemy.orm import Session, defer

from semantica_agent.core.errors import AppError
from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.projects.models import Project

from .delivery import delivered_query
from .models import DtbPullBatch, DtbPullConfig, ZoneBTableSnapshot

logger = logging.getLogger(__name__)

VERSION = "zone-b-v1"
WITHOUT_EXPORTS = (defer(DtbPullBatch.raw_tables_json), defer(DtbPullBatch.raw_tasks_json))
BATCH_SUMMARY = (*WITHOUT_EXPORTS, defer(DtbPullBatch.manifest_json))


def lock_project(session: Session, project_id: str) -> None:
    # SQLite ignores FOR UPDATE. Take its writer lock before reading the current slot.
    if session.get_bind().dialect.name == "sqlite":
        session.execute(
            update(Project)
            .where(Project.project_id == project_id)
            .values(b_table_count=Project.b_table_count)
        )
    else:
        session.scalar(
            select(Project.project_id).where(Project.project_id == project_id).with_for_update()
        )


def latest_delivered_batch(db, project_id):
    """Keep the two-value interface used by grain and admission checks."""
    return db.execute(
        delivered_query(project_id, DtbPullBatch.batch_id, DtbPullBatch.scope_hash)
    ).one_or_none()


def delivered_snapshot(
    session: Session, project_id: str, *, summary: bool = False
) -> DtbPullBatch | None:
    """Downstream consumers can only see a completed delivery."""
    options = BATCH_SUMMARY if summary else WITHOUT_EXPORTS
    return session.scalar(delivered_query(project_id, DtbPullBatch).options(*options))


# Existing downstream imports expect the latest usable snapshot.
latest_success = delivered_snapshot


def latest_pull(session: Session, project_id: str, *, summary: bool = False) -> DtbPullBatch | None:
    return session.scalar(
        select(DtbPullBatch)
        .options(*(BATCH_SUMMARY if summary else WITHOUT_EXPORTS))
        .where(DtbPullBatch.project_id == project_id, DtbPullBatch.status == "succeeded")
        .order_by(DtbPullBatch.created_at.desc(), DtbPullBatch.batch_id.desc())
        .limit(1)
    )


def text_sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _entry(row: ZoneBTableSnapshot) -> dict:
    return {
        "table_fqn": row.table_fqn,
        "raw_static_hash": row.raw_static_hash,
        "schema_core_hash": row.schema_core_hash,
        "schema_meta_hash": row.schema_meta_hash,
        "lineage_hash": row.lineage_hash,
        "etl_ast_hash": row.etl_ast_hash,
        "lineage_collected": row.lineage_collected,
        "query_policy": row.query_policy,
        "b1_sha256": text_sha256(row.b1_ossie_yaml),
        "b2_sha256": text_sha256(row.b2_lineage_json),
        "b3_sha256": text_sha256(row.b3_etl_sql),
        "cross_table_candidates": json.loads(row.cross_table_candidates_json),
    }


def manifest_for(batch: DtbPullBatch, tables: list[ZoneBTableSnapshot]) -> dict:
    ordered = sorted(tables, key=lambda row: row.table_fqn)
    entries = [_entry(row) for row in ordered]
    if [e["table_fqn"] for e in entries] != json.loads(batch.table_fqns_json):
        raise ValueError("Incomplete table set")
    if any(
        row.batch_id != batch.batch_id
        or row.project_id != batch.project_id
        or row.b1_sha256 != entry["b1_sha256"]
        for row, entry in zip(ordered, entries, strict=True)
    ):
        raise ValueError("Inconsistent table provenance")
    return {
        "version": VERSION,
        "project_id": batch.project_id,
        "batch_id": batch.batch_id,
        "scope_hash": batch.scope_hash,
        "total_count": len(entries),
        "deletion_candidates": json.loads(batch.changes_json or "{}").get("removed", []),
        "tables": entries,
        "attachments": {"tables": batch.table_artifact_sha256, "tasks": batch.task_artifact_sha256},
        "lineage_collected": json.loads(batch.scope_snapshot_json)["include_lineage"],
    }


def scope_reset_since(session: Session, baseline: DtbPullBatch) -> bool:
    # A random ID breaks ordering ties but cannot establish which scope came first.
    return (
        session.scalar(
            select(DtbPullBatch.batch_id)
            .filter_by(project_id=baseline.project_id, status="succeeded", scope_changed=True)
            .where(
                DtbPullBatch.created_at >= baseline.created_at,
                DtbPullBatch.batch_id != baseline.batch_id,
            )
            .limit(1)
        )
        is not None
    )


def _published_baseline(session: Session, batch: DtbPullBatch) -> DtbPullBatch | None:
    from semantica_agent.modules.builds.models import Build, CurrentRelease

    pointer = session.get(CurrentRelease, batch.project_id)
    if not pointer:
        return None
    build = session.scalar(
        select(Build).where(
            Build.project_id == batch.project_id, Build.release_id == pointer.release_id
        )
    )
    if not build or not build.b_version or text_sha256(build.manifest) != build.published_digest:
        raise ValueError("Invalid release baseline")
    baseline = session.get(DtbPullBatch, build.b_version, options=WITHOUT_EXPORTS)
    if (
        not baseline
        or baseline.project_id != batch.project_id
        or not baseline.manifest_json
        or baseline.snapshot_status != "imported"
        or baseline.manifest_sha256 != json.loads(build.manifest)["manifest_sha256"]
    ):
        raise ValueError("Invalid published warehouse snapshot")
    if baseline.scope_hash != batch.scope_hash or scope_reset_since(session, baseline):
        return None
    return baseline


def pending_batches():
    # Pick the latest success before filtering so a held batch never revives an older one.
    batch, cfg = DtbPullBatch, DtbPullConfig
    latest = (
        select(batch.batch_id)
        .where(batch.project_id == cfg.project_id, batch.status == "succeeded")
        .order_by(batch.created_at.desc(), batch.batch_id.desc())
        .correlate(cfg)
        .limit(1)
        .scalar_subquery()
    )
    return (
        select(batch.project_id, batch.batch_id, batch.triggered_by_user_id, batch.manifest_sha256)
        .join(cfg, cfg.project_id == batch.project_id)
        .join(Project, Project.project_id == batch.project_id)
        .where(
            Project.status == "active",
            Project.project_type == "warehouse",
            cfg.auto_deliver_and_publish.is_(True),
            cfg.baseline_pending.is_(False),
            cfg.approved_scope_hash == cfg.scope_hash,
            cfg.scope_hash == batch.scope_hash,
            batch.batch_id == latest,
            batch.snapshot_status == "staged_readonly",
            batch.error_code.is_(None),
            batch.failure_category.is_(None),
        )
    )


def require_clean(batch):
    if (
        batch.error_code == "CIRCUIT_BREAKER_TRIGGERED"
        or batch.failure_category == "circuit_breaker"
    ):
        raise AppError.conflict(
            "CIRCUIT_BREAKER_TRIGGERED", "批次已触发熔断，请核实来源和范围后重新拉取"
        )
    if (
        batch.error_code
        or batch.failure_category
        or batch.status != "succeeded"
        or not json.loads(batch.table_fqns_json)
    ):
        raise AppError.conflict("SNAPSHOT_BLOCKED", "批次未通过完整性检查，禁止交付")


def drop_policy(config):
    return dict(
        max_deletions=config.max_deletions,
        max_table_drop_ratio=config.max_table_drop_ratio,
        max_column_drop_ratio=config.max_column_drop_ratio,
        max_single_table_column_drop_ratio=config.max_single_table_column_drop_ratio,
    )


def _counts(session, batch):
    """Only project per-table counts, never historical column definitions."""
    table = ZoneBTableSnapshot
    columns = table.columns_json
    if session.get_bind().dialect.name == "postgresql":
        columns = cast(columns, JSON)
    prior = dict(
        session.execute(
            select(table.table_fqn, func.json_array_length(columns)).filter_by(
                project_id=batch.project_id, batch_id=batch.batch_id
            )
        ).all()
    )
    if sorted(prior) != json.loads(batch.table_fqns_json):
        raise ValueError("Incomplete delivery baseline")
    return prior


def _drop_check(session, previous, counts, config):
    prior = _counts(session, previous) if previous else {}
    if not prior and not counts:
        return "tables=0", dict(metric="tables", before=0, after=0)

    def check(metric, before, after, limit, table=None):
        if before and ((before - after) / before > limit or (metric == "tables" and not after)):
            reason = (
                f"baseline={previous.batch_id} {table or metric}={before}->{after} max_drop={limit}"
            )
            return reason, dict(
                metric=metric,
                baseline_batch_id=previous.batch_id,
                table_fqn=table,
                before=before,
                after=after,
                max_drop_ratio=limit,
            )
        return None

    result = check("tables", len(prior), len(counts), config.max_table_drop_ratio) or check(
        "columns", sum(prior.values()), sum(counts.values()), config.max_column_drop_ratio
    )
    if result:
        return result
    for name in sorted(counts.keys() & prior.keys()):
        if result := check(
            "single_table_columns",
            prior[name],
            counts[name],
            config.max_single_table_column_drop_ratio,
            name,
        ):
            return result
    return None, None


def _policy_snapshot(config, previous, published=None):
    return dict(
        baseline_batch_id=previous.batch_id if previous else None,
        published_baseline_id=published.batch_id if published else None,
        config_updated_at=config.updated_at.isoformat(),
        **drop_policy(config),
    )


def stage(
    batch: DtbPullBatch,
    tables: list[ZoneBTableSnapshot],
    previous: DtbPullBatch | None,
    config: DtbPullConfig,
    counts: dict[str, int],
    *,
    session: Session,
) -> tuple[str | None, dict | None]:
    from .snapshot_store import digest

    manifest = manifest_for(batch, tables)
    reason, detail = _drop_check(session, previous, counts, config)
    # Only the opt-in legacy cap accumulates removals against the last release.
    # A policy relaxation during polling must not silently authorize an earlier pull.
    original = json.loads(batch.scope_snapshot_json)
    limits = [cap for cap in (config.max_deletions, original.get("max_deletions")) if cap]
    limit = min(limits, default=0)
    published = _published_baseline(session, batch) if limit and previous else None
    batch.scope_snapshot_json = json.dumps(
        {**original, **_policy_snapshot(config, previous, published)}
    )
    changed, removed, comparable = _changes(session, batch, previous, manifest, limit)
    batch.changed_table_count = len(changed)
    if limit and len(removed) > limit and not reason:
        raise AppError.conflict(
            "DELETION_LIMIT_EXCEEDED",
            f"删除候选 {len(removed)} 张，超过上限 {limit}，请复核来源后重拉",
        )
    batch.deletion_inference_allowed = comparable and not reason
    batch.changes_json = json.dumps({"changed": changed, "removed": removed})
    manifest["deletion_candidates"] = removed
    batch.manifest_json = json.dumps(
        manifest, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    )
    batch.manifest_sha256 = digest(manifest)
    return reason, detail


def _changes(session, batch, previous, manifest, limit):
    from .snapshot_store import digest

    published = _published_baseline(session, batch) if limit and previous else None
    previous = published or previous
    prior = {}
    comparable = False
    if (
        previous
        and previous.scope_hash == batch.scope_hash
        and previous.manifest_json
        and not batch.scope_changed
        and (published or not scope_reset_since(session, previous))
    ):
        old = json.loads(previous.manifest_json)
        if (
            digest(old) != previous.manifest_sha256
            or old["batch_id"] != previous.batch_id
            or old["scope_hash"] != batch.scope_hash
        ):
            raise ValueError("Damaged baseline")
        comparable = old["version"] == VERSION
        if comparable:
            prior = {entry["table_fqn"]: entry for entry in old["tables"]}
    current = {entry["table_fqn"]: entry for entry in manifest["tables"]}
    # Carry unresolved removals only before the first release of this approved scope.
    missing = prior.keys() - current.keys()
    outstanding = (
        set(old["deletion_candidates"]) if limit and comparable and not published else set()
    )
    removed = sorted(missing | (outstanding - current.keys()))
    changed = sorted(
        [name for name, entry in current.items() if entry != prior.get(name)] + list(missing)
    )
    return changed, removed, comparable


def _is_current(session, config, batch):
    if config.project_id != batch.project_id or config.scope_epoch != json.loads(
        batch.scope_snapshot_json
    ).get("scope_epoch", 1):
        return False
    if batch.snapshot_status == "imported":
        return latest_delivered_batch(session, batch.project_id) == (
            batch.batch_id,
            batch.scope_hash,
        )
    latest = latest_pull(session, batch.project_id, summary=True)
    return (
        batch.snapshot_status == "staged_readonly" and latest and latest.batch_id == batch.batch_id
    )


def checked_manifest(session, config, batch):
    from .snapshot_store import digest

    require_clean(batch)
    if (
        not _is_current(session, config, batch)
        or not batch.manifest_json
        or config.baseline_pending
        or config.scope_hash != batch.scope_hash
        or config.approved_scope_hash != config.scope_hash
    ):
        raise AppError.conflict("SNAPSHOT_STALE", "请核对最新完整批次及其授权范围")
    tables = list(
        session.scalars(
            select(ZoneBTableSnapshot).where(
                ZoneBTableSnapshot.project_id == batch.project_id,
                ZoneBTableSnapshot.batch_id == batch.batch_id,
            )
        )
    )
    try:
        manifest = manifest_for(batch, tables)
        if manifest != json.loads(batch.manifest_json) or digest(manifest) != batch.manifest_sha256:
            raise ValueError("Manifest mismatch")
        return manifest, tables
    except (ValueError, KeyError, TypeError) as exc:
        raise AppError.conflict("SNAPSHOT_INVALID", "只读快照与清单不符") from exc


def check_delivery(session: Session, root: Path, config: DtbPullConfig, batch: DtbPullBatch) -> str:
    verified_delivery_tables(session, root, config, batch)
    return batch.manifest_sha256


def verified_delivery_tables(
    session: Session, root: Path, config: DtbPullConfig, batch: DtbPullBatch
) -> list[ZoneBTableSnapshot]:
    """Return the same rows verified against the manifest and the read-only delivery."""
    from .snapshot_store import verify

    manifest, tables = checked_manifest(session, config, batch)
    try:
        verify(root, manifest, tables)
    except FileNotFoundError as exc:
        raise AppError.conflict("SNAPSHOT_NOT_DELIVERED", "只读快照尚未交付") from exc
    except (ValueError, OSError, KeyError, TypeError) as exc:
        raise AppError.conflict("SNAPSHOT_INVALID", "只读快照与清单不符") from exc
    return tables


def enqueue_verified(
    session: Session,
    config: DtbPullConfig,
    batch: DtbPullBatch,
    verified: str,
    user_id: str,
    ts: datetime,
) -> None:
    from .snapshot_store import digest

    require_clean(batch)
    if (
        not _is_current(session, config, batch)
        or config.baseline_pending
        or batch.manifest_sha256 != verified
        or batch.scope_hash != config.scope_hash
        or config.approved_scope_hash != config.scope_hash
        or not batch.manifest_json
        or digest(json.loads(batch.manifest_json)) != verified
    ):
        raise AppError.conflict("SNAPSHOT_STALE", "核验期间批次或授权范围已变化")
    if batch.build_job_id:
        return
    previous = delivered_snapshot(session, batch.project_id)
    if config.current_batch_id and (not previous or not previous.manifest_json):
        raise AppError.conflict("SNAPSHOT_STALE", "已交付基线不可用")
    scope = json.loads(batch.scope_snapshot_json)
    published = _published_baseline(session, batch) if config.max_deletions and previous else None
    if any(scope.get(k) != v for k, v in _policy_snapshot(config, previous, published).items()):
        reason, detail = (
            _drop_check(session, previous, _counts(session, batch), config)
            if previous
            else (None, None)
        )
        limit = config.max_deletions
        if limit and not reason:
            _, removed, _ = _changes(
                session, batch, previous, json.loads(batch.manifest_json), limit
            )
            if len(removed) > limit:
                reason = f"删除候选 {len(removed)} 张，超过上限 {limit}"
        if reason:
            batch.failure_stage = "verify_integrity"
            batch.failure_category = "circuit_breaker"
            batch.error_code = "CIRCUIT_BREAKER_TRIGGERED"
            batch.error_message = reason
            batch.updated_at = ts
            batch.deletion_inference_allowed = False
            batch.integrity_checks_json = json.dumps(
                {
                    **json.loads(batch.integrity_checks_json),
                    "circuit_breaker_reason": reason,
                    "circuit_breaker_detail": detail,
                }
            )
            require_clean(batch)
    batch.build_job_id = f"job_{uuid4().hex[:12]}"
    config.current_batch_id = batch.batch_id
    session.get(Project, batch.project_id).b_table_count = len(json.loads(batch.table_fqns_json))
    batch.snapshot_status = "imported"
    batch.updated_at = ts
    from ..jobs.dispatch import register

    register(session, batch.build_job_id, batch.project_id, "s07_build")
    session.add(
        BackgroundJob(
            job_id=batch.build_job_id,
            project_id=batch.project_id,
            kind="s07_build",
            dedupe_key=f"s07_build:b:{batch.manifest_sha256}",
            state="pending_dispatch",
            user_id=user_id,
            input_version=VERSION,
            created_at=ts,
            updated_at=ts,
            payload_json=json.dumps(
                {
                    "project_id": batch.project_id,
                    "batch_id": batch.batch_id,
                    "scope_hash": batch.scope_hash,
                    "manifest_sha256": batch.manifest_sha256,
                }
            ),
        )
    )
    # The import already holds Project (#20). Do not enter the manual IAM (#10) path.
    session.flush()
    try:
        with session.begin_nested():
            from ..distillation.evolution.verification import enqueue_import_alignment

            enqueue_import_alignment(session, batch)
    except Exception as exc:
        # Optional admission must never roll back the imported batch or S07 event.
        logger.info(
            "DTB alignment skipped batch=%s code=%s",
            batch.batch_id,
            exc.code if isinstance(exc, AppError) else type(exc).__name__,
        )
