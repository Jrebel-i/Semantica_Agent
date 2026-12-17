"""Recover the last reviewed pending definition even after an intervening deletion."""

from sqlalchemy import select

from semantica_agent.core.errors import AppError
from semantica_agent.modules.distillation.models import DistillationRevision

from .models import ZoneCCommit
from .native import ontology_data
from .validator import load_strict_yaml


def dependencies_match(original, candidate):
    return set(original.get("depends_on_metrics", [])) == set(
        candidate.get("depends_on_metrics", [])
    )


def pending_history(session, project_id, refs):
    from semantica_agent.modules.distillation.usecases import reviewed_files

    wanted = set(refs)
    if not wanted:
        return {}
    c, r = ZoneCCommit, DistillationRevision
    rows = (
        select(c, r)
        .outerjoin(
            r,
            (r.project_id == c.project_id)
            & (r.proposal_id == c.proposal_id)
            & (r.revision == c.revision),
        )
        .where(c.project_id == project_id, c.file_path.startswith("ontology/"))
        .order_by(c.created_at.desc(), c.commit_id.desc())
        .execution_options(yield_per=32)
    )
    found = {}
    for commit, revision in session.execute(rows):
        if not revision or revision.manifest_sha256 != commit.manifest_sha256:
            raise AppError(
                status_code=409, code="ONTOLOGY_HISTORY_INVALID", message="无法核验本体历史审批修订"
            )
        files, _ = reviewed_files(revision)
        file = next((f for f in files if f["file_path"] == commit.file_path), None)
        if not file or file["content_sha256"] != commit.content_sha256:
            raise AppError(
                status_code=409,
                code="ONTOLOGY_HISTORY_INVALID",
                message="本体历史文件与审批摘要不符",
            )
        if file["operation"] == "delete":
            continue
        doc = load_strict_yaml(file["yaml_content"])
        for item in ontology_data(doc).get("pending_metrics", []):
            if item["ref"] in wanted:
                found[item["ref"]] = item
                wanted.remove(item["ref"])
        if not wanted:
            break
    return found
