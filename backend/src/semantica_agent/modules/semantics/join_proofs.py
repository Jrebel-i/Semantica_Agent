"""Bind an authorized full-snapshot quality report to one directed physical JOIN."""

import hashlib
import json
import re
from collections import defaultdict
from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.exc import MultipleResultsFound

from semantica_agent.core.errors import AppError
from semantica_agent.modules.distillation.models import DistillationDecision
from semantica_agent.modules.warehouse.publication import latest_success

_UNSET = object()


def scope(batch, join, items):
    data = {k: v for k, v in join.payload.items() if k != "quality_report_sha256"}
    sides = ("from", "to")
    # S09 reconstructs fields from release evidence, which includes runtime
    # eligibility. Hash the reviewed expressions, excluding derived flags.
    datasets = []
    for side in sides:
        dataset = items["dataset:" + data[side]].payload
        fields = {
            name: {k: v for k, v in field.items() if k != "blocked_dialects"}
            for name, field in dataset["fields"].items()
        }
        datasets.append(dict(dataset, fields=fields))

    def columns(pair):
        return [ds["fields"][pair[k]]["column"] for k, ds in zip(sides, datasets, strict=True)]

    mapping = json.dumps([data, *datasets], sort_keys=True, separators=(",", ":")).encode()
    return dict(
        project_id=batch.project_id,
        batch_id=batch.batch_id,
        source_sha256=batch.manifest_sha256,
        mapping_sha256=hashlib.sha256(mapping).hexdigest(),
        ref=join.ref,
        direction=[data[k] for k in sides],
        tables=[ds["table_ref"] for ds in datasets],
        keys=[columns(pair) for pair in data["join_keys"]],
        alignment=columns(data["partition_alignment"]) if "partition_alignment" in data else None,
        cardinality=data["cardinality"],
    )


class Side(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    rows: int = Field(gt=0)
    distinct_keys: int = Field(ge=0)
    null_keys: int = Field(ge=0)
    overlapping_intervals: int = Field(ge=0)


class Report(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    kind: Literal["full_snapshot"]
    scope: dict
    verified_by: str = Field(pattern=r"\S", max_length=128)
    verified_at: str
    expires_at: str
    left: Side | None = None
    right: Side


def _read(path, limit):
    if path.is_symlink() or not path.is_file():
        raise ValueError
    with path.open("rb") as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError
    return raw


def report_for(
    session,
    expected,
    digest,
    *,
    latest_batch=_UNSET,
    revoked_digests: set[str] | None = None,
):
    """Only the independent quality publisher can update the read-only authorization pointer."""
    pid = expected["project_id"]
    root = session.get_bind().get_execution_options().get("zone_a_root")
    latest = latest_success(session, pid, summary=True) if latest_batch is _UNSET else latest_batch
    if (
        not root
        or not latest
        or latest.snapshot_status != "imported"
        or latest.batch_id != expected["batch_id"]
        or not latest.manifest_sha256
        or latest.manifest_sha256 != expected["source_sha256"]
    ):
        raise ValueError("来源批次已变化或未完成交付")
    if revoked_digests is not None:
        revoked = digest in revoked_digests
    else:
        revoked = bool(
            session.scalar(
                select(DistillationDecision.decision_id)
                .where(
                    DistillationDecision.project_id == pid,
                    DistillationDecision.action == "revoke_join",
                    DistillationDecision.evidence_sha256 == digest,
                )
                .limit(1)
            )
        )
    if revoked:
        raise ValueError("质量证明已撤销")
    folder = root / "join_quality" / pid
    name = expected["ref"].removeprefix("join:")
    try:
        if (
            not re.fullmatch(r"[a-zA-Z0-9_-]+", pid)
            or not re.fullmatch(r"[a-z][a-z0-9_]*__[a-z][a-z0-9_]*", name)
            or not re.fullmatch(r"[0-9a-f]{64}", digest)
            or folder.parent.is_symlink()
            or folder.is_symlink()
            or _read(folder / (name + ".active"), 128).strip() != digest.encode()
        ):
            raise ValueError
        raw = _read(folder / (digest + ".json"), 65536)
        if (
            hashlib.sha256(raw).hexdigest() != digest
            or _read(folder / (name + ".active"), 128).strip() != digest.encode()
        ):
            raise ValueError
        report = Report.model_validate_json(raw)
        start = datetime.fromisoformat(report.verified_at)
        end = datetime.fromisoformat(report.expires_at)
        if not start.tzinfo or not end.tzinfo:
            raise ValueError
    except (OSError, ValueError, OverflowError):
        raise ValueError("未找到可核对的授权全量质量报告") from None
    if report.scope != expected:
        raise ValueError("质量报告与关联方向、键、映射或来源范围不符")
    if not start <= datetime.now(UTC) < end:
        raise ValueError("质量报告未生效或已过期")
    for side in ["right", "left"] if expected["cardinality"] == "OneToOne" else ["right"]:
        counts = getattr(report, side)
        if (
            not counts
            or counts.rows != counts.distinct_keys
            or counts.null_keys
            or counts.overlapping_intervals
        ):
            raise ValueError(("右侧" if side == "right" else "左侧") + "缺少唯一性证明或有效期重叠")
    return report.model_dump()


def review_reports(session, project, files, batch_id, *, actor_user_id, grain_permission):
    """Validate the actual proposed bytes, before both S11 approval and Git commit."""
    from .baselines import current_files, load_documents
    from .ledger import analyze
    from .validator import load_zone_c

    changed = {
        row["file_path"]: load_zone_c(row["file_path"], row["yaml_content"])
        for row in files
        if row["layer"] == "semantic"
    }
    targets = {
        join["ref"]
        for doc in changed.values()
        for relationship in doc.get("relationships", [])
        for join in [relationship["nonportable_extensions"][0]["data"]]
        if join.get("quality_report_sha256")
    }
    if not targets:
        return {}
    docs = load_documents(current_files(session, project.project_id).values())
    items = analyze(
        session,
        project,
        docs | changed,
        batch_id,
        include_yaml=False,
        reviewing=targets,
        actor_user_id=actor_user_id,
        grain_permission=grain_permission,
    )
    reports = {}
    for ref in sorted(targets):
        item = items.get(ref)
        if item and item.file_path in changed and item.sql_eligible and item.join_proof:
            reports[ref] = item.join_proof
        else:
            reports[ref] = dict(error=("、".join(item.issues) if item else "") or "缺少有效关联")
    return reports


def require_join_reports(session, project, files, batch_id, *, actor_user_id, grain_permission):
    for ref, report in review_reports(
        session,
        project,
        files,
        batch_id,
        actor_user_id=actor_user_id,
        grain_permission=grain_permission,
    ).items():
        if report.get("error"):
            raise AppError.conflict("JOIN_REPORT_INVALID", f"{ref} · {report['error']}")


def _approval_query(pid: str, batch_id: str):
    from semantica_agent.modules.distillation.models import DistillationRevision

    from .models import ZoneCCommit, ZoneCFile

    return (
        select(ZoneCFile.file_path, ZoneCCommit, DistillationRevision, DistillationDecision)
        .select_from(ZoneCFile)
        .join(
            ZoneCCommit,
            (ZoneCCommit.project_id == pid)
            & (ZoneCCommit.file_path == ZoneCFile.file_path)
            & (ZoneCCommit.commit_sha == ZoneCFile.commit_sha)
            & (ZoneCCommit.content_sha256 == ZoneCFile.content_sha256),
        )
        .join(
            DistillationRevision,
            (DistillationRevision.project_id == pid)
            & (DistillationRevision.proposal_id == ZoneCCommit.proposal_id)
            & (DistillationRevision.revision == ZoneCCommit.revision)
            & (DistillationRevision.manifest_sha256 == ZoneCCommit.manifest_sha256),
        )
        .join(
            DistillationDecision,
            (DistillationDecision.project_id == pid)
            & (DistillationDecision.proposal_id == ZoneCCommit.proposal_id)
            & (DistillationDecision.revision == ZoneCCommit.revision)
            & (DistillationDecision.manifest_sha256 == ZoneCCommit.manifest_sha256)
            & (DistillationDecision.evidence_sha256 == DistillationRevision.evidence_sha256)
            & (DistillationDecision.action == "approve"),
        )
        .where(
            ZoneCFile.project_id == pid,
            DistillationRevision.b_snapshot_ref == batch_id,
        )
    )


def prefetch_join_approvals(session, pid: str, batch_id: str, file_paths: set[str]):
    from .models import ZoneCFile

    grouped = defaultdict(list)
    if not file_paths:
        return grouped
    rows = session.execute(
        _approval_query(pid, batch_id).where(ZoneCFile.file_path.in_(file_paths))
    ).all()
    for path_val, commit_row, rev_row, dec_row in rows:
        grouped[path_val].append((commit_row, rev_row, dec_row))
    return grouped


def approved_proof(session, item, report, *, prefetched_rows=None):
    """A baseline import or a pasted hash is never itself an approval."""
    from .batch_validator import frozen_manifest_matches
    from .models import ZoneCFile

    pid = item.join_scope["project_id"]
    path = item.file_path
    if prefetched_rows is not None:
        matches = prefetched_rows.get(path, [])
        if len(matches) > 1:
            raise MultipleResultsFound("Multiple rows were found when one or none was required")
        row = matches[0] if matches else None
    else:
        found = session.execute(
            _approval_query(pid, item.join_scope["batch_id"]).where(ZoneCFile.file_path == path)
        ).one_or_none()
        row = found[1:] if found else None
    if not row:
        raise ValueError("缺少同版 S11 审批")
    commit, revision, decision = row
    files = json.loads(revision.files_json)
    if not frozen_manifest_matches(files, commit.manifest_sha256) or not any(
        f["file_path"] == path and f["content_sha256"] == commit.content_sha256 for f in files
    ):
        raise ValueError("审批文件摘要不符")
    return dict(
        report,
        report_sha256=item.payload["quality_report_sha256"],
        commit=commit.commit_sha,
        proposal_id=commit.proposal_id,
        revision=commit.revision,
        decision_id=decision.decision_id,
        reviewer_user_id=decision.reviewer_user_id,
        manifest_sha256=commit.manifest_sha256,
        evidence_sha256=decision.evidence_sha256,
    )
