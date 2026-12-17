"""Versioned document governance. The published build is the sole policy pointer."""

import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select

from semantica_agent.core.errors import AppError
from semantica_agent.modules.distillation.models import DistillationProposal
from semantica_agent.modules.documents.models import ZoneADocument, ZoneAMigrationTask
from semantica_agent.modules.documents.snapshots import current_snapshot_ref
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.jobs.models import BackgroundJob

from .models import Build, CurrentRelease
from .policy import baseline, digest

Mode = Literal["bootstrap", "continuous", "frozen"]
DEFAULT = {"mode": "bootstrap", "online_recall": True}


class PolicyChange(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    expected_release: str = Field(pattern="^[0-9a-f]{32}$")
    preview_sha256: str = Field(pattern="^[0-9a-f]{64}$")
    mode: Mode
    online_recall: bool
    reason: str = Field(min_length=1, max_length=200)
    authorize_unfreeze: bool = False
    reviews: dict[str, Literal["covered", "background"]] = Field(default_factory=dict)
    regression: str = Field(default="", max_length=500)
    regression_differences: int = Field(default=0, ge=0)


class SourceReview(BaseModel):
    filename: str
    version_id: str
    evidence_refs: list[str]
    terms: list[str]


class PolicyPreview(BaseModel):
    release_id: str
    preview_sha256: str
    mode: Mode
    online_recall: bool
    documents: list[SourceReview]
    blockers: list[str]
    pending_reviews: int
    pending_tasks: int
    recommended: Mode
    reason: str
    regression: str
    pending_mode: Mode | None


def conflict(message):
    return AppError(status_code=409, code="ZONE_A_POLICY_CONFLICT", message=message)


def authorize(actor, pid):
    for permission in ("iam:grant_users", "knowledge:assets", "builds:manage"):
        require_permission(actor, permission, project_id=pid)


def pending(session, pid):
    return session.scalar(
        select(Build.document_mode)
        .join(BackgroundJob)
        .where(
            Build.project_id == pid,
            Build.release_id.is_(None),
            BackgroundJob.state.not_in(["failed", "succeeded"]),
        )
    )


def guard_write(session, pid):
    from semantica_agent.modules.warehouse.publication import lock_project

    lock_project(session, pid)
    current = session.get(CurrentRelease, pid)
    if current:
        policy = baseline(session, pid, current.release_id).get("a_policy", DEFAULT)
        mode = session.scalar(
            select(Build.document_mode).where(
                Build.project_id == pid, Build.release_id == current.release_id
            )
        )
        if mode != policy.get("mode") and not (mode is None and policy == DEFAULT):
            raise conflict("文档策略与发布清单不一致")
        if policy.get("mode") not in {"bootstrap", "continuous"}:
            raise conflict("文档已冻结，仅允许核验历史依据")
    if pending(session, pid) == "frozen":
        raise conflict("文档已冻结或正在冻结，仅允许核验历史依据")


def _coverage(view):
    """Track live C definitions backed by reviewed documents, including file-level anchors."""
    paths = {path for path, review in view["reviews"].items() if review["anchors"]}

    def relevant(node):
        return node.get("file_path") in paths or any(
            ref in view["documents"] for ref in node.get("sources", ())
        )

    active = {node["id"] for node in view["graph"] if node["zone"] == "C" and relevant(node)}
    invalid = {
        ref
        for ref, item in view["evidence"].items()
        if ref in view["quarantine"] and relevant(item)
    }
    for review in view["reviews"].values():
        invalid.update(review.get("stale_targets", ()))
    return active, invalid


def check_coverage(previous, candidate):
    expected, gaps = _coverage(previous)
    active, invalid = _coverage(candidate)
    if gaps or invalid or expected - active:
        raise conflict("文档承接规则已失效或被隔离，请先修复并重新发布")


def pending_migrations(session, pid):
    # A completed candidate can retain "migrating" after a newer version wins.
    # An upload alone does not retire it: a legacy baseline may still be confirmable.
    superseded = (
        select(ZoneADocument.doc_id)
        .where(
            ZoneADocument.project_id == ZoneAMigrationTask.project_id,
            ZoneADocument.doc_id == ZoneAMigrationTask.doc_id,
            ZoneADocument.latest_version_id == ZoneADocument.published_version_id,
            ZoneADocument.published_version_id != ZoneAMigrationTask.version_id,
            ZoneAMigrationTask.status == "migrating",
            ZoneAMigrationTask.stage.in_(["staged_candidate", "stale_ignored"]),
        )
        .exists()
    )
    return session.scalar(
        select(func.count())
        .select_from(ZoneAMigrationTask)
        .where(
            ZoneAMigrationTask.project_id == pid,
            ZoneAMigrationTask.status.in_(["pending", "migrating"]),
            ~superseded,
        )
    )


def preview(session, project):
    pid = project.project_id
    current = session.get(CurrentRelease, pid)
    if not current:
        raise conflict("请先完成首次发布")
    view = baseline(session, pid, current.release_id)
    policy = view.get("a_policy", DEFAULT)
    blockers = []
    if (
        current_snapshot_ref(session, pid) != view["a_version"]
        or (project.git_head or "empty_tree") != view["c_commit"]
    ):
        blockers.append("文档或语义版本已变化，请先发布最新知识")
    tasks = pending_migrations(session, pid)
    if tasks:
        blockers.append("请先完成在途文档迁移")
    coverage = view.get("evidence_coverage", {})
    proposals = [
        row.proposal_id
        for row in session.execute(
            select(
                DistillationProposal.proposal_id,
                DistillationProposal.status,
                DistillationProposal.commit_status,
                DistillationProposal.approved_revision,
            )
            .where(
                DistillationProposal.project_id == pid,
                (DistillationProposal.status == "pending_review")
                | (
                    (DistillationProposal.status == "approved")
                    & DistillationProposal.committed_at.is_(None)
                ),
            )
            .order_by(DistillationProposal.proposal_id)
        )
        if not (
            row.status == "approved"
            and row.commit_status == "evidence_only"
            and row.approved_revision is not None
            and coverage.get(row.proposal_id, {}).get("revision") == row.approved_revision
        )
    ]
    if proposals:
        blockers.append("仍有待审校或待提交的修订")
    from collections import defaultdict

    links_by_version = defaultdict(set)
    terms_by_version = defaultdict(set)
    active, gaps = _coverage(view)
    paths = {n["file_path"] for n in view["graph"] if n["id"] in active}
    for path, review in view["reviews"].items():
        if path not in paths:
            continue
        for doc_id, version_id in review["anchors"]:
            links_by_version[doc_id, version_id].add(path)
    for mention in view["mentions"]:
        if mention["normalized_term"]:
            terms_by_version[mention["version_id"]].add(mention["normalized_term"])
    documents = []
    for doc in session.scalars(
        select(ZoneADocument)
        .where(ZoneADocument.project_id == pid, ZoneADocument.is_deprecated.is_(False))
        .order_by(ZoneADocument.doc_id)
    ):
        version = doc.latest_version_id
        if not version or version != view["documents"].get(doc.doc_id, {}).get("version_id"):
            blockers.append(f"{doc.filename} 尚有未发布版本")
            continue
        links = sorted(links_by_version[doc.doc_id, version])
        terms = sorted(terms_by_version[version])
        documents.append(
            SourceReview(
                filename=doc.filename, version_id=version, evidence_refs=links, terms=terms
            )
        )
    if gaps:
        blockers.append("文档承接规则已失效或被隔离，请先完成修复")
    token = digest(
        json.dumps(
            [current.release_id, [d.model_dump() for d in documents], blockers, proposals, tasks],
            sort_keys=True,
        )
    )
    return PolicyPreview(
        release_id=current.release_id,
        preview_sha256=token,
        mode=policy["mode"],
        online_recall=policy["online_recall"],
        documents=documents,
        blockers=blockers,
        pending_reviews=len(proposals),
        pending_tasks=tasks,
        recommended="continuous" if project.project_type == "warehouse" else "bootstrap",
        reason=policy.get("reason", ""),
        regression=policy.get("regression", ""),
        pending_mode=pending(session, pid),
    )


def validate(session, project, change):
    live = preview(session, project)
    if change.expected_release != live.release_id or change.preview_sha256 != live.preview_sha256:
        raise conflict("预览已变化，请重新核对")
    if (
        change.mode == "frozen"
        and change.online_recall
        or change.mode == "bootstrap"
        and not change.online_recall
    ):
        raise AppError(
            status_code=422,
            code="ZONE_A_MODE_INVALID",
            message="冷启动需开启召回，冻结归档须关闭召回",
        )
    if live.mode == "frozen" and change.mode != "frozen" and not change.authorize_unfreeze:
        raise conflict("请单独确认解除写入冻结")
    if not change.online_recall:
        if live.blockers:
            raise conflict(live.blockers[0])
        if not change.regression or change.regression_differences:
            raise conflict("请核对金标题集并解决回归差异")
        if set(change.reviews) != {d.version_id for d in live.documents}:
            raise conflict("请逐项确认已迁移规则和背景文档")
        for doc in live.documents:
            if change.reviews[doc.version_id] == "covered" and not doc.evidence_refs:
                raise conflict("未找到已审原文依据，不能标为已承接")


def apply_policy(inputs, previous, change, actor_id):
    policy = (previous or {}).get("a_policy")
    if change:
        policy = {**change.model_dump(), "actor": actor_id}
    if policy:
        inputs["a_policy"] = policy
        if not policy["online_recall"]:
            inputs["chunks"] = [c for c in inputs["chunks"] if c["zone"] != "A"]
