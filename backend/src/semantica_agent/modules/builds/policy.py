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

from .models import Build, RuntimeDisable
from .schemas import BuildDiff


def digest(manifest: str) -> str:
    return hashlib.sha256(manifest.encode()).hexdigest()


def baseline(session: Session, pid: str, version: str) -> dict:
    row = session.scalar(
        select(Build).where(
            Build.project_id == pid, Build.release_id == version, Build.stage == "published"
        )
    )
    if not row or digest(row.manifest) != row.published_digest:
        raise AppError(status_code=409, code="BUILD_BASE_INVALID", message="无法核验生效版本")
    return json.loads(row.manifest)


def comparable(session: Session, previous: dict, candidate: dict) -> bool:
    if previous["scope_hash"] != candidate["scope_hash"]:
        return False
    if not previous["b_version"]:
        return not candidate["b_version"]
    old = session.get(DtbPullBatch, previous["b_version"])
    if not old or old.project_id != candidate["project_id"]:
        raise ValueError("Invalid base batch")
    return not session.scalar(
        select(DtbPullBatch.batch_id)
        .where(
            DtbPullBatch.project_id == old.project_id,
            DtbPullBatch.created_at > old.created_at,
            DtbPullBatch.scope_changed.is_(True),
            DtbPullBatch.status == "succeeded",
        )
        .limit(1)
    )


def restrict(inputs: dict, disabled: dict[str, list[str]]) -> None:
    """Drop SQL material from both index projections, preserving evidence for explanation."""
    if not disabled:
        return
    evidence = inputs["evidence"]
    blocked = set(disabled)
    for ref, reasons in disabled.items():
        inputs["quarantine"][ref] = reasons
        inputs.get("join_proofs", {}).pop(ref, None)
        if ref in evidence:
            evidence[ref]["sql_eligible"] = False
    inputs["graph"] = [n for n in inputs["graph"] if n["id"] not in blocked]
    for n in inputs["graph"]:
        for key in ("sources", "reverse_refs"):
            if key in n:
                n[key] = [ref for ref in n[key] if ref not in blocked]
    inputs["chunks"] = [c for c in inputs["chunks"] if c["source"] not in blocked]


def _require_promotions(inputs, promotions):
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
    promotions.update(pending_history(session, project.project_id, formal - prior.keys()))
    compatible = previous is not None and comparable(session, previous, inputs)
    if mode == "incremental" and (
        not compatible
        or any(previous[k] != inputs[k] for k in ("parser_versions", "index_config"))
        or previous["templates"] != inputs["templates"]
    ):
        raise AppError(
            status_code=409, code="FULL_BUILD_REQUIRED", message="请先按当前范围和配置全量构建"
        )
    if not compatible:
        _require_promotions(inputs, promotions)
        if any(review.get("stale_targets") for review in inputs["reviews"].values()):
            raise ValueError("Cannot verify stale review across scope change")
        return None
    from .diff import compare, repaired

    delta = compare(session, project, previous, inputs)
    proven = repaired(previous, inputs, delta)
    disabled = {k: v for k, v in delta["disabled"].items() if k not in proven}
    restrict(inputs, disabled)
    _require_promotions(inputs, promotions)
    delta["gate"] = (
        "blocked"
        if not delta["impact_known"]
        or delta["counts"]["REMOVED"] > inputs["policy"].get("max_deletions", 0)
        or (strict and (disabled or inputs["quarantine"]))
        else "ready"
    )
    delta["base_snapshot_id"] = previous["b_version"]
    delta["scope_hash"] = inputs["scope_hash"]
    delta["policy_version"] = "strict-v1" if strict else "isolate-v1"
    return delta


def record_disables(session: Session, build: Build, delta: dict):
    for ref, reasons in delta["disabled"].items():
        session.merge(
            RuntimeDisable(
                project_id=build.project_id,
                ref=ref,
                reasons=json.dumps(reasons, ensure_ascii=False),
                source_job_id=build.job_id,
            )
        )


def current_disables(session: Session, pid: str):
    return list(session.scalars(select(RuntimeDisable).where(RuntimeDisable.project_id == pid)))


def clear_repaired(session: Session, build: Build, inputs: dict):
    tables = {n["id"] for n in inputs["graph"] if n["kind"] == "table"}
    for row in current_disables(session, build.project_id):
        evidence = inputs["evidence"].get(row.ref)
        if (row.ref in tables or evidence and evidence["sql_eligible"]) and row.ref not in inputs[
            "quarantine"
        ]:
            session.delete(row)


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
