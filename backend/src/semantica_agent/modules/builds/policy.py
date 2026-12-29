"""Verify published releases and check incremental compatibility."""

import copy
import hashlib
import json
import threading
from collections import OrderedDict
from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from semantica_agent.core.errors import AppError
from semantica_agent.modules.documents.models import ZoneASnapshotEvent
from semantica_agent.modules.documents.snapshots import _snapshot_ref
from semantica_agent.modules.jobs.models import BackgroundJob as Job
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.warehouse.models import DtbPullBatch
from semantica_agent.modules.warehouse.publication import BATCH_SUMMARY, scope_reset_since

from .models import Build


def digest(manifest: str) -> str:
    return hashlib.sha256(manifest.encode()).hexdigest()


def _verify(row):
    if not row or digest(row.manifest) != row.published_digest:
        raise AppError.conflict("BUILD_BASE_INVALID", "无法核验生效版本")
    return row


def verified_manifest(row) -> dict:
    return json.loads(_verify(row).manifest)


_DELIVERY_KEYS = (
    "project_id",
    "c_commit",
    "group_id",
    "executor_id",
    "commit_review",
    "commit_reviews",
    "evidence_coverage",
    "reviews",
    "c_file_sha256",
    "b_version",
    "manifest_sha256",
    "scope_hash",
)
_SUMMARY_CACHE_MAX = 512
_CACHE_LOCK = threading.Lock()
_PARSE_LOCK = threading.Lock()


@dataclass(frozen=True)
class BuildSummary:
    delivery: dict
    approval_keys: frozenset[tuple[str, int]] | None


_SUMMARY_CACHE: OrderedDict[tuple[str, str, str], BuildSummary] = OrderedDict()


def clear_manifest_summary_cache() -> None:
    with _CACHE_LOCK:
        _SUMMARY_CACHE.clear()


def _extract_summary(view: dict) -> BuildSummary:
    from .views import approval_refs

    delivery = {k: view[k] for k in _DELIVERY_KEYS if k in view}
    try:
        keys: frozenset[tuple[str, int]] | None = frozenset(approval_refs(view).keys())
    except (AttributeError, KeyError, TypeError, ValueError):
        keys = None
    return BuildSummary(delivery=delivery, approval_keys=keys)


def _snapshot_summary(entry: BuildSummary) -> BuildSummary:
    return BuildSummary(
        delivery=copy.deepcopy(entry.delivery),
        approval_keys=entry.approval_keys,
    )


def _cache_get(key: tuple[str, str, str]) -> BuildSummary | None:
    with _CACHE_LOCK:
        entry = _SUMMARY_CACHE.get(key)
        if entry is not None:
            _SUMMARY_CACHE.move_to_end(key)
            return _snapshot_summary(entry)
        return None


def _cache_put(key: tuple[str, str, str], value: BuildSummary) -> None:
    with _CACHE_LOCK:
        _SUMMARY_CACHE[key] = _snapshot_summary(value)
        _SUMMARY_CACHE.move_to_end(key)
        while len(_SUMMARY_CACHE) > _SUMMARY_CACHE_MAX:
            _SUMMARY_CACHE.popitem(last=False)


def _load_summary_locked(
    db: Session, pid: str, job_id: str, expected_actual: str | None
) -> BuildSummary | None:
    """Load, verify, and cache one build manifest while holding _PARSE_LOCK."""
    if expected_actual is not None:
        cached = _cache_get((pid, job_id, expected_actual))
        if cached is not None:
            return cached
    raw_row = None
    view = None
    try:
        raw_row = db.execute(
            select(Build.manifest, Build.published_digest).where(
                Build.project_id == pid, Build.job_id == job_id
            )
        ).first()
        if not raw_row or not raw_row.manifest or not raw_row.published_digest:
            return None
        actual = digest(raw_row.manifest)
        if actual != raw_row.published_digest or (
            expected_actual is not None and actual != expected_actual
        ):
            return None
        cache_key = (pid, job_id, actual)
        cached = _cache_get(cache_key)
        if cached is not None:
            return cached
        view = json.loads(raw_row.manifest)
        if not isinstance(view, dict):
            return None
        summary = _extract_summary(view)
    except (AppError, TypeError, ValueError):
        return None
    finally:
        raw_row = None
        view = None
    _cache_put(cache_key, summary)
    return _snapshot_summary(summary)


def iter_published_summaries(
    db: Session,
    pid: str,
    *,
    release_id: str | None = None,
    c_commits: set[str] | None = None,
    order_by_job_updated: bool = False,
):
    """Yield verified slim summaries for published builds without retaining large manifests.

    On PostgreSQL, digest verification runs in SQL over the live manifest bytes so warm calls
    transfer zero manifest payloads; cold misses are serialized one row at a time to bound RSS,
    and _PARSE_LOCK is always released before yielding to consumers.
    """
    pg = db.get_bind().dialect.name == "postgresql"
    cols = [Build.job_id, Build.published_digest, Build.c_commit]
    if order_by_job_updated:
        cols.append(Job.updated_at)
    if pg:
        cols.append(
            func.encode(func.sha256(func.convert_to(Build.manifest, "UTF8")), "hex").label(
                "actual_digest"
            )
        )
    stmt = select(*cols).where(
        Build.project_id == pid,
        Build.stage == "published",
        Build.release_id.is_not(None),
    )
    if order_by_job_updated:
        stmt = stmt.join(Job, (Job.project_id == pid) & (Job.job_id == Build.job_id)).order_by(
            Job.updated_at
        )
    else:
        stmt = stmt.order_by(Build.job_id)
    if release_id is not None:
        stmt = stmt.where(Build.release_id == release_id)
    elif c_commits is not None:
        stmt = stmt.where(Build.c_commit.in_(c_commits))

    for row in list(db.execute(stmt)):
        expected = row.published_digest
        if not expected:
            continue
        expected_actual: str | None = None
        summary: BuildSummary | None = None
        if pg:
            expected_actual = row.actual_digest
            if not expected_actual or expected_actual != expected:
                continue
            summary = _cache_get((pid, row.job_id, expected_actual))
        if summary is None:
            with _PARSE_LOCK:
                summary = _load_summary_locked(db, pid, row.job_id, expected_actual)
        if summary is not None:
            yield row, summary


def published_row(session: Session, pid: str, version: str, *columns):
    return session.execute(
        select(Build.manifest, Build.published_digest, *columns).filter_by(
            project_id=pid, release_id=version, stage="published"
        )
    ).first()


def verified_release(session: Session, pid: str, version: str, *columns):
    return _verify(published_row(session, pid, version, *columns))


def baseline(session: Session, pid: str, version: str) -> dict:
    return json.loads(verified_release(session, pid, version).manifest)


def comparable(session: Session, previous: dict, candidate: dict) -> bool:
    if previous["scope_hash"] != candidate["scope_hash"]:
        return False
    if not previous["b_version"]:
        return not candidate["b_version"]
    old = session.get(DtbPullBatch, previous["b_version"], options=BATCH_SUMMARY)
    if not old or old.project_id != candidate["project_id"]:
        raise ValueError("Invalid base batch")
    return not scope_reset_since(session, old)


def restrict(inputs: dict, disabled: dict[str, list[str]]) -> None:
    """Drop SQL material from both index projections, preserving evidence for explanation."""
    if not disabled:
        return
    evidence = inputs["evidence"]
    blocked = set(disabled)
    proofs = inputs.get("grain_proofs", {})
    for name, proof in list(proofs.items()):
        remaining = [ref for ref in proof["affected_refs"] if ref not in blocked]
        if remaining:
            proofs[name] = dict(proof, affected_refs=remaining)
        else:
            del proofs[name]
    for ref, reasons in disabled.items():
        inputs["quarantine"][ref] = sorted(set(inputs["quarantine"].get(ref, ())) | set(reasons))
        inputs.get("join_proofs", {}).pop(ref, None)
        if ref in evidence:
            evidence[ref]["sql_eligible"] = False
    inputs["graph"] = [n for n in inputs["graph"] if n["id"] not in blocked]
    for n in inputs["graph"]:
        for key in ("sources", "reverse_refs"):
            if key in n:
                n[key] = [ref for ref in n[key] if ref not in blocked]
    inputs["chunks"] = [c for c in inputs["chunks"] if c["source"] not in blocked]


def _check_documents(session: Session, previous: dict, candidate: dict) -> None:
    """Reject disappearance of previously published documents without withdrawal events."""
    for view in (previous, candidate):
        active = [
            (doc, data["version_id"], data["snapshot_sha256"])
            for doc, data in sorted(view["documents"].items())
        ]
        version = view["a_version"]
        cutoff = 0 if version == "a_snap_empty" else int(version.split("_")[2])
        if version != _snapshot_ref(view["project_id"], cutoff, active):
            raise ValueError("Incomplete document inputs")
    missing = previous["documents"].keys() - candidate["documents"].keys()
    if missing:
        events = session.scalars(
            select(ZoneASnapshotEvent)
            .where(
                ZoneASnapshotEvent.project_id == candidate["project_id"],
                ZoneASnapshotEvent.doc_id.in_(missing),
                ZoneASnapshotEvent.event_id <= cutoff,
            )
            .order_by(ZoneASnapshotEvent.event_id)
        )
        latest = {e.doc_id: e for e in events}
        if missing != latest.keys() or any(
            e.kind != "withdrawn" or e.event_id <= previous["documents"][doc]["event_id"]
            for doc, e in latest.items()
        ):
            raise ValueError("Missing withdrawal evidence")


def assess(
    session: Session, project: Project, previous: dict | None, inputs: dict, mode: str
) -> None:
    _ = project
    if mode == "incremental" and (
        previous is None
        or not comparable(session, previous, inputs)
        or any(
            previous.get(k) != inputs[k] for k in ("parser_versions", "index_config", "templates")
        )
    ):
        raise AppError.conflict("FULL_BUILD_REQUIRED", "请先按当前范围和配置全量构建")
    if previous is not None:
        _check_documents(session, previous, inputs)
