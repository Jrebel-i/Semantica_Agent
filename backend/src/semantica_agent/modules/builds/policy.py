"""Gate comparable releases and fence physical paths independently of the current pointer."""

import hashlib
import json

from sqlalchemy import select
from sqlalchemy.orm import Session

from semantica_agent.core.errors import AppError
from semantica_agent.modules.iam.usecases import _format_utc
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.semantics.promotions import dependencies_match, pending_history
from semantica_agent.modules.warehouse.models import DtbPullBatch
from semantica_agent.modules.warehouse.publication import BATCH_SUMMARY, scope_reset_since

from .impacts import carry_pending, changes, entries, publication_proofs, save
from .models import Build
from .schemas import BuildDiff


def digest(manifest: str) -> str:
    return hashlib.sha256(manifest.encode()).hexdigest()


def _verify(row):
    if not row or digest(row.manifest) != row.published_digest:
        raise AppError.conflict("BUILD_BASE_INVALID", "无法核验生效版本")
    return row


def verified_manifest(row) -> dict:
    return json.loads(_verify(row).manifest)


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


def _require_promotions(session, inputs, promotions):
    from ..semantics.promotions import promotion_verified, reviewed_revision

    if not promotions:
        return
    nodes = {node["id"]: node for node in inputs["graph"]}
    for ref, original in promotions.items():
        node = nodes.get(ref)
        evidence = inputs["evidence"].get(ref)
        if (
            not node
            or node["kind"] != "metric"
            or not node.get("sql_eligible")
            or not evidence
            or not evidence.get("sql_eligible")
            or ref in inputs["quarantine"]
            or not dependencies_match(original, node["payload"])
            or not promotion_verified(
                session,
                inputs["project_id"],
                ref,
                original,
                node["payload"],
                reviewed_revision(
                    session, inputs["project_id"], inputs["reviews"].get(node["file_path"])
                ),
                inputs,
            )
        ):
            raise ValueError("待绑定指标转正缺少物理资格或业务依赖变化")


def assess(
    session: Session, project: Project, previous: dict | None, inputs: dict, mode: str, strict: bool
) -> dict | None:
    prior = {node["id"]: node for node in (previous or {}).get("graph", [])}
    formal = set(inputs.get("metric_index", {}).get("by_ref", {})) | {
        r for r in inputs["evidence"] if r.startswith("metric:")
    }
    promotions = {
        ref: prior[ref]["payload"]
        for ref in formal & prior.keys()
        if prior[ref]["kind"] == "pending_metric"
    }
    # Quarantine removes the searchable node, but retains its formal execution record.
    # Recovering such a record is a repair, not a new pending-to-formal transition.
    existing = (previous or {}).get("evidence", {})
    promotions.update(
        pending_history(session, project.project_id, formal - prior.keys() - existing.keys())
    )
    compatible = previous is not None and comparable(session, previous, inputs)
    if mode == "incremental" and (
        not compatible
        or any(previous[k] != inputs[k] for k in ("parser_versions", "index_config"))
        or previous["templates"] != inputs["templates"]
    ):
        raise AppError.conflict("FULL_BUILD_REQUIRED", "请先按当前范围和配置全量构建")
    if not compatible:
        carry_pending(session, previous, inputs)
        _require_promotions(session, inputs, promotions)
        if any(review.get("stale_targets") for review in inputs["reviews"].values()):
            raise ValueError("Cannot verify stale review across scope change")
        return None
    from .diff import compare, repaired_reasons

    delta = compare(session, project, previous, inputs)
    proven = repaired_reasons(previous, inputs, delta)
    disabled = {
        ref: pending
        for ref, reasons in delta["disabled"].items()
        if (pending := [reason for reason in reasons if reason not in proven.get(ref, set())])
    }
    publication_proofs(session, previous, inputs, delta, proven)
    restrict(inputs, disabled)
    _require_promotions(session, inputs, promotions)
    delta["gate"] = (
        "blocked"
        if not delta["impact_known"]
        or (
            inputs.get("ossie_revision")
            and any(
                set(review.get("stale_documents", [])) & inputs["documents"].keys()
                for review in inputs["reviews"].values()
            )
        )
        or delta["counts"]["REMOVED"] > inputs["policy"].get("max_deletions", 0)
        or (strict and (disabled or inputs["quarantine"]))
        else "ready"
    )
    delta["base_snapshot_id"] = previous["b_version"]
    delta["scope_hash"] = inputs["scope_hash"]
    delta["policy_version"] = "strict-v1" if strict else "isolate-v1"
    return delta


def record_disables(session: Session, build: Build, delta: dict):
    if not delta["disabled"]:
        return
    prior = baseline(session, build.project_id, build.base_release)
    items = entries(session, prior)
    for item in changes(prior, json.loads(build.manifest), delta):
        items.setdefault(item["id"], item)
    save(session, build, items)


def report_for(row, version: str | None, risk: str | None, cursor: int) -> BuildDiff | None:
    if not row:
        return None
    build, job = row
    if not build.report_json:
        return None
    data = json.loads(build.report_json)
    entries = [e for e in data["entries"] if not risk or e["risk"] == risk]
    end = cursor + 50
    data["entries"] = entries[cursor:end]
    if data["gate"] != "blocked":
        data["gate"] = (
            "published" if build.release_id else "failed" if job.state == "failed" else "ready"
        )
    return BuildDiff(
        **data,
        job_id=job.job_id,
        base_release_id=build.base_release,
        target_snapshot_id=build.b_version,
        c_commit=build.c_commit,
        a_snapshot=build.a_version,
        rules_version="s07-v1",
        generated_at=_format_utc(job.created_at),
        next_cursor=end if end < len(entries) else None,
        stale=version != (build.release_id or build.base_release),
    )
