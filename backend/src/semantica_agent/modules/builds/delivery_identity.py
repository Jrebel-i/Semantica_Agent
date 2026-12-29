"""Separate verified physical content from the provenance of each B delivery."""

import json

from sqlalchemy import func, select

from semantica_agent.core.errors import AppError
from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.warehouse.models import DtbPullBatch, DtbPullConfig
from semantica_agent.modules.warehouse.snapshot_store import digest

from .models import Build, CurrentRelease, Rollback


def _strict_pairs(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("Duplicate JSON key")
        obj[key] = value
    return obj


def _strict_loads(raw: str):
    return json.loads(raw, object_pairs_hook=_strict_pairs)


def content_digest(batch: DtbPullBatch) -> str:
    """Called only after checking the manifest, projected tables and delivered files."""
    material = json.loads(batch.manifest_json)
    # Removal candidates describe a transition, not the resulting immutable table set.
    del material["batch_id"], material["deletion_candidates"]
    material["scope_epoch"] = json.loads(batch.scope_snapshot_json).get("scope_epoch", 1)
    return digest(material)


def same_delivery(pinned: dict, live: dict) -> bool:
    """The two independently verified manifests may differ only in B provenance."""
    if (
        not pinned.get("b_content_sha256")
        or pinned["b_content_sha256"] != live.get("b_content_sha256")
        or not pinned.get("b_version")
        or not live.get("b_version")
        or pinned["b_version"] == live["b_version"]
    ):
        return False

    # Model evidence is compiled against the selected batch. Never normalize arbitrary
    # references, source text, approval evidence, mapping, model or policy revisions.
    def normalized(view):
        batch = view["b_version"]
        evidence = {
            ref: {**row, "batch_id": None} if row.get("batch_id") == batch else row
            for ref, row in view["evidence"].items()
        }
        return digest({**view, "b_version": None, "manifest_sha256": None, "evidence": evidence})

    return normalized(pinned) == normalized(live)


def equivalent_release(session, base, previous, candidate):
    """Choose an existing published release or a paused rollback before taking the lock."""
    from collections import defaultdict, deque

    from .policy import baseline

    pid = candidate["project_id"]
    if same_delivery(previous, candidate):
        return base
    # The worker stamps the job when it publishes. A forward publication breaks
    # the chain even when a later rollback returns to the same release.
    published_at = session.scalar(
        select(func.max(BackgroundJob.updated_at))
        .join(Build)
        .where(Build.project_id == pid, Build.stage == "published")
    )
    if published_at is None:
        return None
    # Load all rollback hops since the last forward publish in one query and walk
    # backward from `base` so equal timestamps or random UUID ordering cannot skip
    # earlier rolled-back releases in a multi-hop chain (e.g. R3 -> R2 -> R1).
    hops = session.scalars(
        select(Rollback)
        .where(Rollback.project_id == pid, Rollback.created_at >= published_at)
        .order_by(Rollback.created_at.desc(), Rollback.rollback_id.desc())
    ).all()
    by_target: dict[str, list[Rollback]] = defaultdict(list)
    for hop in hops:
        by_target[hop.target].append(hop)
    seen_releases = {base}
    queue: deque[tuple[str, object | None]] = deque([(base, None)])
    while queue:
        target, before = queue.popleft()
        for step in by_target.get(target, ()):
            if before is not None and step.created_at > before:
                continue
            prev_rel = step.previous
            if prev_rel in seen_releases:
                continue
            seen_releases.add(prev_rel)
            if same_delivery(baseline(session, pid, prev_rel), candidate):
                return prev_rel
            queue.append((prev_rel, step.created_at))
    return None


def verify_equivalent_receipt(db, project_id, build, batch, *, job=None) -> bool:
    """Verify both ends of a direct receipt, including the immutable delivery content."""
    from .policy import verified_manifest

    if (
        not batch
        or batch.project_id != project_id
        or batch.status != "succeeded"
        or batch.snapshot_status != "imported"
        or not batch.build_job_id
        or not build
        or build.project_id != project_id
        or build.stage != "published"
        or not build.b_version
        or build.b_version == batch.batch_id
    ):
        return False
    build_job = db.scalar(
        select(BackgroundJob).filter_by(project_id=project_id, job_id=build.job_id)
    )
    if not build_job or build_job.kind != "s07_build" or build_job.state != "succeeded":
        return False
    if job is None:
        job = db.scalar(
            select(BackgroundJob).filter_by(project_id=project_id, job_id=batch.build_job_id)
        )
    if (
        not job
        or job.job_id != batch.build_job_id
        or job.project_id != project_id
        or job.kind != "s07_build"
        or job.state != "succeeded"
    ):
        return False
    config = db.get(DtbPullConfig, project_id)
    if (
        not config
        or config.baseline_pending
        or config.scope_hash != batch.scope_hash
        or config.approved_scope_hash != batch.scope_hash
    ):
        return False
    scope_epoch = config.scope_epoch
    try:
        if _strict_loads(job.result_json or "{}") != {"equivalent_to": build.job_id}:
            return False
        event = _strict_loads(job.payload_json)
        if event != {
            "project_id": project_id,
            "batch_id": batch.batch_id,
            "manifest_sha256": batch.manifest_sha256,
            "scope_hash": batch.scope_hash,
        }:
            return False
        manifest = _strict_loads(batch.manifest_json)
        scope_snapshot = _strict_loads(batch.scope_snapshot_json)
        if (
            not isinstance(manifest, dict)
            or not isinstance(scope_snapshot, dict)
            or manifest["batch_id"] != batch.batch_id
            or manifest["project_id"] != project_id
            or manifest["scope_hash"] != batch.scope_hash
            or scope_snapshot.get("scope_epoch", 1) != scope_epoch
            or digest(manifest) != batch.manifest_sha256
        ):
            return False
        view = verified_manifest(build)
        return (
            view.get("b_version") == build.b_version
            and view.get("project_id") == project_id
            and view.get("scope_hash") == batch.scope_hash
            and content_digest(batch) == view.get("b_content_sha256")
        )
    except (AppError, TypeError, AttributeError, KeyError, ValueError):
        return False


def matches_snapshot(
    db, project_id, pinned, delivered, *, release_id=None, require_latest: bool = True
) -> bool:
    """Historical repeats must independently point to the same current release."""
    from ..warehouse.publication import WITHOUT_EXPORTS, delivered_snapshot

    if require_latest and pinned == delivered:
        return True
    if not pinned or not delivered:
        return False
    current = db.get(CurrentRelease, project_id)
    if not current or (release_id is not None and current.release_id != release_id):
        return False
    if require_latest:
        batch = delivered_snapshot(db, project_id)
    else:
        batch = db.scalar(
            select(DtbPullBatch)
            .options(*WITHOUT_EXPORTS)
            .filter_by(
                project_id=project_id,
                batch_id=delivered,
                status="succeeded",
                snapshot_status="imported",
            )
        )
    if not batch or batch.batch_id != delivered:
        return False
    build = db.scalar(
        select(Build).filter_by(
            project_id=project_id,
            release_id=current.release_id,
            stage="published",
            b_version=pinned,
        )
    )
    if not build:
        return False
    if not require_latest and pinned == delivered:
        build_job = db.scalar(
            select(BackgroundJob).filter_by(project_id=project_id, job_id=build.job_id)
        )
        config = db.get(DtbPullConfig, project_id)
        if (
            not build_job
            or build_job.kind != "s07_build"
            or build_job.state != "succeeded"
            or not config
            or config.baseline_pending
            or config.scope_hash != batch.scope_hash
            or config.approved_scope_hash != batch.scope_hash
        ):
            return False
        try:
            scope_snapshot = _strict_loads(batch.scope_snapshot_json)
            return (
                isinstance(scope_snapshot, dict)
                and scope_snapshot.get("scope_epoch", 1) == config.scope_epoch
            )
        except (TypeError, AttributeError, ValueError):
            return False
    return verify_equivalent_receipt(db, project_id, build, batch)
