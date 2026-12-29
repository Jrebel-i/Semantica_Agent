"""Separate verified physical content from the provenance of each B delivery."""

import json

from semantica_agent.modules.warehouse.models import DtbPullBatch
from semantica_agent.modules.warehouse.snapshot_store import digest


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
    from sqlalchemy import select

    from .models import Rollback
    from .policy import baseline

    pid = candidate["project_id"]
    if same_delivery(previous, candidate):
        return base
    rolled_back = session.scalar(
        select(Rollback.previous)
        .where(Rollback.project_id == pid, Rollback.target == base)
        .order_by(Rollback.created_at.desc(), Rollback.rollback_id.desc())
        .limit(1)
    )
    if rolled_back and same_delivery(baseline(session, pid, rolled_back), candidate):
        return rolled_back
    return None


def matches_snapshot(db, project_id, pinned, delivered, *, release_id=None) -> bool:
    """Allow a verified repeat of this current release in read-side freshness checks only."""
    if pinned == delivered:
        return True
    if not pinned or not delivered:
        return False
    from sqlalchemy import select

    from ..jobs.models import BackgroundJob
    from ..warehouse.models import DtbPullConfig
    from ..warehouse.publication import delivered_snapshot
    from .models import Build, CurrentRelease
    from .policy import verified_manifest

    current = db.get(CurrentRelease, project_id)
    if not current or (release_id is not None and current.release_id != release_id):
        return False
    latest = delivered_snapshot(db, project_id)
    if not latest or latest.batch_id != delivered or not latest.build_job_id:
        return False
    job = db.scalar(
        select(BackgroundJob).filter_by(
            project_id=project_id,
            job_id=latest.build_job_id,
            state="succeeded",
            kind="s07_build",
        )
    )
    if not job:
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
    try:
        if json.loads(job.result_json or "{}") != {"equivalent_to": build.job_id}:
            return False
        event = json.loads(job.payload_json)
        if event != {
            "project_id": project_id,
            "batch_id": delivered,
            "manifest_sha256": latest.manifest_sha256,
            "scope_hash": latest.scope_hash,
        }:
            return False
        view = verified_manifest(build)
        return (
            view.get("b_version") == pinned
            and view.get("project_id") == project_id
            and view.get("scope_hash") == latest.scope_hash
            and json.loads(latest.scope_snapshot_json).get("scope_epoch", 1)
            == db.get(DtbPullConfig, project_id).scope_epoch
            and digest(json.loads(latest.manifest_json)) == latest.manifest_sha256
            and content_digest(latest) == view.get("b_content_sha256")
        )
    except (TypeError, AttributeError, KeyError, ValueError):
        return False
