"""Single-scenario edits over a versioned file, linked to S11 manual revisions."""

import difflib
import hashlib
import json
from typing import Any
from uuid import uuid4

from pydantic import BaseModel
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from semantica_agent.core.errors import AppError
from semantica_agent.modules.distillation.models import DistillationProposal, DistillationRevision
from semantica_agent.modules.documents.models import ZoneADocument
from semantica_agent.modules.documents.snapshots import current_snapshot_ref
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.usecases import resolve_job_actor

from .mapping_types import build_assets
from .models import ZoneCDraft, ZoneCFile
from .usecases import (
    CreateZoneCDraftInput,
    _draft_to_summary,
    _require_zone_c_project,
    _ScenarioDocuments,
)
from .validator import (
    load_strict_yaml,
    scenario_document_ids,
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
    stale: bool = False


def _invalid(message):
    return AppError(status_code=422, code="SCENARIO_INPUT_INVALID", message=message)


def _conflict(current=None):
    return AppError(
        status_code=409,
        code="REVISION_CONFLICT",
        message="场景基准或修订已变化，请比较后重新加载",
        data={"current": _draft_to_summary(current).model_dump() if current else None},
    )


def _files(session, pid):
    return {
        f.file_path: f
        for f in session.scalars(select(ZoneCFile).where(ZoneCFile.project_id == pid))
    }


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
    if payload.base_commit != (
        project.git_head or "empty_tree"
    ) or payload.a_snapshot_ref != current_snapshot_ref(session, project.project_id):
        # Select the column directly, bypassing ORM rows cached before the project lock.
        latest = session.scalar(
            select(ZoneCFile.yaml_content).where(
                ZoneCFile.project_id == project.project_id, ZoneCFile.file_path == payload.file_path
            )
        )
        raise AppError(
            status_code=409,
            code="SEMANTIC_BASE_COMMIT_CONFLICT",
            message="提交或文档版本已变化，请查看最新内容",
            data={"current": {"yaml_content": latest or ""}},
        )


def editor_data(engine, pid, actor, ref, proposal_id):
    require_permission(actor, "knowledge:assets", project_id=pid)
    with Session(engine) as session:
        project = _require_zone_c_project(session, pid, require_writable=False)
        files = _files(session, pid)
        docs = {path: load_strict_yaml(f.yaml_content) for path, f in files.items()}
        assets = build_assets(docs, include_yaml=False)
        choices = [
            ScenarioChoice(ref=a.ref, name=a.name)
            for a in assets.values()
            if a.kind in {"metric", "concept"} and "deprecated" not in a.payload
        ]
        choices.extend(
            ScenarioChoice(ref=d.doc_id, name=d.filename, version=d.published_version_id)
            for d in session.scalars(
                select(ZoneADocument).where(
                    ZoneADocument.project_id == pid,
                    ZoneADocument.is_deprecated.is_(False),
                    ZoneADocument.published_version_id.is_not(None),
                )
            )
        )
        result = ScenarioEditorData(
            project_id=pid,
            base_commit=project.git_head or "empty_tree",
            a_snapshot_ref=current_snapshot_ref(session, pid),
            choices=choices,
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
        raise AppError(status_code=404, code="SCENARIO_NOT_FOUND", message="场景或草稿不可用")


def save_scenario(engine, pid, payload: CreateZoneCDraftInput, actor, request_id, now):
    from semantica_agent.modules.distillation.usecases import register_manual_zone_c_draft_proposal

    path = validate_zone_c_path(payload.file_path)
    ref = payload.scenario_ref
    if (
        not path.startswith("scenarios/")
        or not ref
        or not payload.base_commit
        or not payload.a_snapshot_ref
        or payload.expected_revision is None
        or bool(payload.expected_revision) != bool(payload.proposal_id)
    ):
        raise _invalid("请指定场景、基准提交、文档版本和草稿修订")
    with Session(engine) as session, session.begin():
        if engine.dialect.name == "sqlite":
            session.execute(text("BEGIN IMMEDIATE"))
        project = _require_zone_c_project(session, pid, require_writable=True)
        files = _files(session, pid)
        docs = {p: load_strict_yaml(f.yaml_content) for p, f in files.items()}
        original = docs.get(path, {}).get("scenarios", [])
        exists = any(item["ref"] == ref for item in original)
        _require_base(session, project, payload)
        if (payload.operation == "create" and path in files) or (
            payload.operation != "create" and not exists
        ):
            raise _invalid("操作与场景基准不一致")
        peer_ids = {
            key
            for name, peer in docs.items()
            if name != path and peer.get("layer") == "scenario"
            for key in scenario_document_ids(peer["scenarios"])
        }
        resolver = _ScenarioDocuments(session, pid, payload.a_snapshot_ref)

        def resolve(ids):
            return resolver(ids | peer_ids)

        doc, source, canonical, operation = _prepare(resolve, project, payload, docs, original)
        if peer_ids and resolver.snapshot is None:
            resolve(set())
        session.refresh(project, with_for_update=True)
        _require_zone_c_project(session, pid, require_writable=True)
        fresh = resolve_job_actor(session, user_id=actor.user.user_id, job_id=actor.session_id)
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
                (_ref(rev) == ref or (row.file_path == path and payload.operation == "create"))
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
                base_commit=files[path].commit_sha if path in files else None,
            )
            session.add(draft)
        draft.yaml_content = source
        draft.operation = operation
        draft.content_sha256 = hashlib.sha256(source.encode()).hexdigest()
        draft.revision = payload.expected_revision + 1
        draft.updated_at = now
        baseline = files[path].yaml_content if path in files else ""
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
            operation=operation,
            layer="scenario",
            template_version=1,
            base_commit=draft.base_commit,
            # S06 retains the editable source. S11 signs the exact normalized overlay bytes.
            canonical_yaml=canonical,
            structured_doc=doc,
            content_sha256=hashlib.sha256(canonical.encode()).hexdigest(),
            diff_text=_diff(path, baseline, canonical),
            commit_message=draft.commit_message,
            scenario_ref=ref,
            scenario_versions=resolver.versions,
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


def _prepare(resolve, project, payload, docs, original):
    ref = payload.scenario_ref
    untouched = [s for s in original if s["ref"] != ref]
    operation = payload.operation
    structured = payload.structured_doc
    source = payload.yaml_content
    if source is not None and structured is not None:
        raise _invalid("请仅提交 YAML 或表单之一")
    if operation == "delete":
        if source is not None or structured is not None:
            raise _invalid("删除申请不能夹带正文")
        if not untouched:
            return {}, "", "", "delete"
        structured = dict(layer="scenario", template_version=1, scenarios=untouched)
        source = None
        operation = "update"
    result = validate_zone_c_document(
        file_path=payload.file_path,
        yaml_content=source,
        structured_doc=structured,
        project_type=project.project_type,
        peer_docs=docs,
        resolve_documents=resolve,
    )
    if not result.valid:
        first = result.issues[0]
        raise AppError(
            status_code=422,
            code=first.code,
            message=f"{first.path} · {first.message}",
            data={"issues": [i.to_dict() for i in result.issues]},
        )
    doc = result.structured_doc
    if (
        original
        and payload.operation == "update"
        and [s["ref"] for s in doc["scenarios"]] != [s["ref"] for s in original]
    ):
        raise _invalid("请保留场景稳定键和场景顺序")
    if payload.operation != "delete" and (
        not any(s["ref"] == ref for s in doc["scenarios"])
        or [s for s in doc["scenarios"] if s["ref"] != ref] != untouched
    ):
        raise _invalid("请仅编辑指定场景并保留稳定键和同文件其他场景")
    return doc, source or result.normalized_yaml, result.normalized_yaml, operation
