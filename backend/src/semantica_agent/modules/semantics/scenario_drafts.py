"""Single-scenario edits over a versioned file, linked to S11 manual revisions."""

import difflib
import hashlib
import json
from copy import deepcopy
from typing import Any
from uuid import uuid4

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import begin_sqlite_write, read_snapshot
from semantica_agent.modules.distillation.models import DistillationProposal, DistillationRevision
from semantica_agent.modules.documents.snapshots import current_snapshot_ref
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.usecases import resolve_job_actor
from semantica_agent.modules.projects.usecases import get_project_or_404

from .baselines import current_files, load_documents
from .mapping_types import build_assets
from .models import ZoneCDraft, ZoneCFile
from .native import ontology_data
from .usecases import (
    CreateZoneCDraftInput,
    _draft_to_summary,
    _require_zone_c_project,
)
from .validator import (
    load_strict_yaml,
    validate_zone_c_document,
    validate_zone_c_path,
)


class ScenarioChoice(BaseModel):
    ref: str
    name: str
    version: str | None = None


class ScenarioEditorData(BaseModel):
    project_id: str
    file_path: str = ""
    scenario_ref: str = ""
    base_commit: str
    a_snapshot_ref: str
    proposal_id: str | None = None
    revision: int = 0
    operation: str = "create"
    yaml_content: str = ""
    structured_doc: dict[str, Any] | None = None
    choices: list[ScenarioChoice]
    ontologies: dict[str, dict[str, Any]] = {}
    stale: bool = False


def _invalid(message):
    return AppError.invalid("SCENARIO_INPUT_INVALID", message)


def _conflict(current=None):
    return AppError.conflict(
        "REVISION_CONFLICT",
        "场景基准或修订已变化，请比较后重新加载",
        data={"current": _draft_to_summary(current).model_dump() if current else None},
    )


def _pending(session, pid):
    return session.execute(
        select(ZoneCDraft, DistillationProposal, DistillationRevision)
        .join(DistillationProposal, DistillationProposal.proposal_id == ZoneCDraft.proposal_id)
        .join(
            DistillationRevision,
            (DistillationRevision.proposal_id == ZoneCDraft.proposal_id)
            & (DistillationRevision.revision == DistillationProposal.current_revision),
        )
        .where(
            ZoneCDraft.project_id == pid,
            ZoneCDraft.source == "manual",
            ZoneCDraft.layer == "scenario",
            ZoneCDraft.status == "pending_review",
            DistillationProposal.project_id == pid,
            DistillationProposal.source == "manual",
            DistillationProposal.linked_draft_id == ZoneCDraft.draft_id,
            DistillationProposal.status == "pending_review",
            DistillationRevision.project_id == pid,
        )
    )


def _ref(rev):
    try:
        (file,) = json.loads(rev.files_json)
        return file["scenario_ref"]
    except (TypeError, KeyError, ValueError):
        raise _conflict() from None


def _require_base(session, project, payload):
    head = project.git_head or "empty_tree"
    snapshot = current_snapshot_ref(session, project.project_id)
    if payload.base_commit != head or payload.a_snapshot_ref != snapshot:
        latest = session.scalar(
            select(ZoneCFile.yaml_content).where(
                ZoneCFile.project_id == project.project_id, ZoneCFile.file_path == payload.file_path
            )
        )
        raise AppError.conflict(
            "SEMANTIC_BASE_COMMIT_CONFLICT",
            "提交或文档版本已变化，请查看最新内容",
            data={
                "current": {
                    "yaml_content": latest or "",
                    "base_commit": head,
                    "a_snapshot_ref": snapshot,
                }
            },
        )


def editor_data(engine, pid, actor, ref, proposal_id):
    require_permission(actor, "knowledge:assets", project_id=pid)
    with read_snapshot(engine) as session:
        project = _require_zone_c_project(session, pid, require_writable=False)
        files = current_files(session, pid, ordered=False)
        docs = load_documents(files.values())
        assets = build_assets(docs, include_yaml=False)
        choices = [
            ScenarioChoice(ref=a.ref, name=a.name)
            for a in assets.values()
            if a.kind in {"metric", "concept", "pending_metric", "knowledge"}
            and "deprecated" not in a.payload
        ]
        result = ScenarioEditorData(
            project_id=pid,
            base_commit=project.git_head or "empty_tree",
            a_snapshot_ref=current_snapshot_ref(session, pid),
            choices=choices,
            ontologies={p: d for p, d in docs.items() if p.startswith("ontology/")}
            if not ref and not proposal_id
            else {},
        )
        if proposal_id:
            for draft, _, rev in _pending(session, pid):
                if draft.proposal_id == proposal_id and (not ref or _ref(rev) == ref):
                    result.proposal_id = proposal_id
                    result.revision = rev.revision
                    result.scenario_ref = _ref(rev)
                    result.file_path = draft.file_path
                    result.operation = draft.operation
                    result.stale = (
                        rev.base_c_commit != result.base_commit
                        or rev.a_snapshot_ref != result.a_snapshot_ref
                    )
                    result.base_commit = rev.base_c_commit
                    result.a_snapshot_ref = rev.a_snapshot_ref
                    result.yaml_content = draft.yaml_content
                    result.structured_doc = (
                        load_strict_yaml(draft.yaml_content) if draft.yaml_content else None
                    )
                    return result
        elif not ref:
            return result
        elif ref in assets and assets[ref].kind == "scenario":
            result.scenario_ref = ref
            result.operation = "update"
            result.file_path = assets[ref].file_path
            result.structured_doc = docs[result.file_path]
            result.yaml_content = files[result.file_path].yaml_content
            return result
        raise AppError.not_found("SCENARIO_NOT_FOUND", "场景或草稿不可用")


def save_scenario(engine, pid, payload: CreateZoneCDraftInput, actor, request_id, now):
    from semantica_agent.modules.distillation.usecases import register_manual_zone_c_draft_proposal

    path = validate_zone_c_path(payload.file_path)
    ref = payload.scenario_ref
    if (
        not path.startswith("ontology/")
        or not ref
        or not payload.base_commit
        or not payload.a_snapshot_ref
        or payload.expected_revision is None
        or bool(payload.expected_revision) != bool(payload.proposal_id)
    ):
        raise _invalid("请指定场景、基准提交、文档版本和草稿修订")
    # Read the head, document snapshot and ontology together. A newer tree can
    # make a valid edit look like an attempt to change another scenario.
    with read_snapshot(engine) as session:
        project = _require_zone_c_project(session, pid, require_writable=True)
        _require_base(session, project, payload)
        files = current_files(session, pid, ordered=False)
        docs = load_documents(files.values())
        original = ontology_data(docs.get(path, {})).get("scenarios", [])
        exists = any(item["ref"] == ref for item in original)
        if path not in files or (payload.operation == "create") == exists:
            raise _invalid("操作与场景基准不一致")
        doc, source, canonical = _prepare(project, payload, docs)
        baseline = files[path].yaml_content
        file_commit = files[path].commit_sha

    with Session(engine) as session, session.begin():
        begin_sqlite_write(session)
        project = get_project_or_404(session, pid, with_for_update=True)
        _require_zone_c_project(session, pid, require_writable=True)
        fresh = resolve_job_actor(
            session, user_id=actor.user.user_id, job_id=actor.session_id, project_id=pid
        )
        require_permission(fresh, "knowledge:assets", project_id=pid)
        _require_base(session, project, payload)
        previous = None
        draft = None
        for row, proposal, rev in _pending(session, pid):
            if row.proposal_id == payload.proposal_id:
                if (
                    _ref(rev) != ref
                    or row.file_path != path
                    or rev.base_c_commit != payload.base_commit
                    or rev.a_snapshot_ref != payload.a_snapshot_ref
                    or rev.revision != payload.expected_revision
                ):
                    raise _conflict(row)
                draft, previous = row, proposal
            elif (
                _ref(rev) == ref
                and rev.base_c_commit == payload.base_commit
                and rev.a_snapshot_ref == payload.a_snapshot_ref
            ):
                raise _conflict(row)
        if payload.proposal_id and not draft:
            raise _conflict()
        if not draft:
            draft = ZoneCDraft(
                draft_id="drf_" + uuid4().hex[:14],
                project_id=pid,
                proposal_id="prop_" + uuid4().hex[:12],
                file_path=path,
                layer="scenario",
                template_version=1,
                source="manual",
                created_by=actor.user.user_id,
                created_at=now,
                base_commit=file_commit,
            )
            session.add(draft)
        draft.yaml_content = source
        draft.operation = payload.operation
        draft.content_sha256 = hashlib.sha256(source.encode()).hexdigest()
        draft.revision = payload.expected_revision + 1
        draft.updated_at = now
        draft.diff_text = _diff(path, baseline, source)
        draft.commit_message = payload.commit_message or ref
        session.flush()
        register_manual_zone_c_draft_proposal(
            session,
            project=project,
            actor=actor,
            request_id=request_id,
            now=now,
            proposal_id=draft.proposal_id,
            draft_id=draft.draft_id,
            file_path=path,
            operation="update",
            layer="ontology",
            template_version=1,
            base_commit=draft.base_commit,
            # S06 retains the editable source. S11 signs the exact normalized overlay bytes.
            canonical_yaml=canonical,
            structured_doc=doc,
            content_sha256=hashlib.sha256(canonical.encode()).hexdigest(),
            diff_text=_diff(path, baseline, canonical),
            commit_message=draft.commit_message,
            scenario_ref=ref,
            previous=previous,
        )
        return _draft_to_summary(draft)


def _diff(path: str, baseline: str, source: str) -> str:
    return "".join(
        difflib.unified_diff(
            baseline.splitlines(keepends=True),
            source.splitlines(keepends=True),
            fromfile="a/" + path,
            tofile="b/" + path,
        )
    )


def require_local_edit(before, after, ref, operation):
    expected = deepcopy(before)
    entries = (
        expected.setdefault("annotations", {})
        .setdefault("semantica", {"schema_version": 1})
        .setdefault("scenarios", [])
    )
    targets = [s for s in ontology_data(after).get("scenarios", []) if s["ref"] == ref]
    if operation == "delete":
        entries[:] = [s for s in entries if s["ref"] != ref]
    elif len(targets) != 1:
        raise _invalid("请保留场景稳定键")
    elif operation == "create":
        entries.append(targets[0])
    else:
        entries[:] = [targets[0] if s["ref"] == ref else s for s in entries]
    if expected != after:
        raise _invalid("请仅编辑指定场景，保留同文件其他定义和顺序")


def _prepare(project, payload, docs):
    ref = payload.scenario_ref
    original = docs[payload.file_path]
    structured = payload.structured_doc
    source = payload.yaml_content
    if source is not None and structured is not None:
        raise _invalid("请仅提交 YAML 或表单之一")
    if payload.operation == "delete":
        if source is not None or structured is not None:
            raise _invalid("删除申请不能夹带正文")
        structured = deepcopy(original)
        root = ontology_data(structured)
        root["scenarios"] = [s for s in root["scenarios"] if s["ref"] != ref]
    result = validate_zone_c_document(
        file_path=payload.file_path,
        yaml_content=source,
        structured_doc=structured,
        project_type=project.project_type,
        peer_docs=docs,
    )
    if not result.valid:
        first = result.issues[0]
        raise AppError.invalid(
            first.code,
            f"{first.path} · {first.message}",
            data={"issues": [i.to_dict() for i in result.issues]},
        )
    doc = result.structured_doc
    require_local_edit(original, doc, ref, payload.operation)
    return doc, source or result.normalized_yaml, result.normalized_yaml
