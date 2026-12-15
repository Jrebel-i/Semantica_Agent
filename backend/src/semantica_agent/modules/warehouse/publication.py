"""Immutable B input and its hand-off to S07. No application writes to the mount."""

import hashlib
import json
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from semantica_agent.core.errors import AppError
from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.projects.models import Project

from .models import DtbPullBatch, DtbPullConfig, ZoneBTableSnapshot

VERSION = "zone-b-v1"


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


def latest_success(session: Session, project_id: str) -> DtbPullBatch | None:
    return session.scalar(
        select(DtbPullBatch)
        .where(DtbPullBatch.project_id == project_id, DtbPullBatch.status == "succeeded")
        .order_by(DtbPullBatch.created_at.desc(), DtbPullBatch.batch_id.desc())
        .limit(1)
    )


def _sha(text: str) -> str:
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
        "b1_sha256": _sha(row.b1_ossie_yaml),
        "b2_sha256": _sha(row.b2_lineage_json),
        "b3_sha256": _sha(row.b3_etl_sql),
        "cross_table_candidates": json.loads(row.cross_table_candidates_json),
    }


def manifest_for(batch: DtbPullBatch, tables: list[ZoneBTableSnapshot]) -> dict:
    entries = [_entry(row) for row in sorted(tables, key=lambda row: row.table_fqn)]
    if [e["table_fqn"] for e in entries] != json.loads(batch.table_fqns_json):
        raise ValueError("Incomplete table set")
    if any(
        row.batch_id != batch.batch_id
        or row.project_id != batch.project_id
        or row.b1_sha256 != _sha(row.b1_ossie_yaml)
        for row in tables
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


def stage(
    batch: DtbPullBatch, tables: list[ZoneBTableSnapshot], previous: DtbPullBatch | None, limit: int
) -> None:
    from .snapshot_store import digest

    manifest = manifest_for(batch, tables)
    prior = {}
    comparable = False
    if (
        previous
        and previous.scope_hash == batch.scope_hash
        and previous.manifest_json
        and not batch.scope_changed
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
    # A successful pull is not a release. Carry missing tables forward until
    # a new approved baseline; a table that reappears is no longer a candidate.
    missing = prior.keys() - current.keys()
    outstanding = set(old["deletion_candidates"]) if comparable else set()
    removed = sorted(missing | (outstanding - current.keys()))
    changed = sorted(
        [name for name, entry in current.items() if entry != prior.get(name)] + list(missing)
    )
    batch.changed_table_count = len(changed)
    if len(removed) > limit:
        raise AppError(
            status_code=409,
            code="DELETION_LIMIT_EXCEEDED",
            message=f"删除候选 {len(removed)} 张，超过上限 {limit}，请复核来源后重拉",
        )
    batch.deletion_inference_allowed = comparable
    batch.changes_json = json.dumps({"changed": changed, "removed": removed})
    manifest["deletion_candidates"] = removed
    batch.manifest_json = json.dumps(
        manifest, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    )
    batch.manifest_sha256 = digest(manifest)


def check_delivery(
    session: Session,
    root: Path,
    config: DtbPullConfig,
    batch: DtbPullBatch,
) -> str:
    from .snapshot_store import digest, verify

    latest = latest_success(session, batch.project_id)
    if (
        not latest
        or latest.batch_id != batch.batch_id
        or not batch.manifest_json
        or config.baseline_pending
        or config.scope_hash != batch.scope_hash
        or config.approved_scope_hash != config.scope_hash
    ):
        raise AppError(
            status_code=409, code="SNAPSHOT_STALE", message="请核对最新完整批次及其授权范围"
        )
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
        verify(root, manifest, tables)
    except FileNotFoundError as exc:
        raise AppError(
            status_code=409, code="SNAPSHOT_NOT_DELIVERED", message="只读快照尚未交付"
        ) from exc
    except (ValueError, OSError, KeyError, TypeError) as exc:
        raise AppError(
            status_code=409, code="SNAPSHOT_INVALID", message="只读快照与清单不符"
        ) from exc
    return batch.manifest_sha256


def enqueue_verified(
    session: Session,
    config: DtbPullConfig,
    batch: DtbPullBatch,
    verified: str,
    user_id: str,
    ts: datetime,
) -> None:
    from .snapshot_store import digest

    latest = latest_success(session, batch.project_id)
    if (
        not latest
        or latest.batch_id != batch.batch_id
        or config.baseline_pending
        or batch.manifest_sha256 != verified
        or batch.scope_hash != config.scope_hash
        or config.approved_scope_hash != config.scope_hash
        or not batch.manifest_json
        or digest(json.loads(batch.manifest_json)) != verified
    ):
        raise AppError(
            status_code=409, code="SNAPSHOT_STALE", message="核验期间批次或授权范围已变化"
        )
    if batch.build_job_id:
        return
    batch.build_job_id = f"job_{uuid4().hex[:12]}"
    batch.snapshot_status = "imported"
    batch.build_status = "queued"
    batch.updated_at = ts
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
