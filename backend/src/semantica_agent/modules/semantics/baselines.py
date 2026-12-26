"""Project-scoped Zone C baselines shared by validation and human review."""

import hashlib
import json
from copy import deepcopy
from functools import lru_cache

from sqlalchemy import select
from sqlalchemy.orm import Session, load_only

from semantica_agent.modules.projects.models import Project

from .batch_validator import BaselineFileRecord
from .models import ZoneCCommit, ZoneCFile
from .validator import load_zone_c


def current_files(
    session: Session, project_id: str, *, ordered: bool = True
) -> dict[str, ZoneCFile]:
    query = select(ZoneCFile).filter_by(project_id=project_id)
    if ordered:
        query = query.order_by(ZoneCFile.file_path)
    return {row.file_path: row for row in session.scalars(query)}


@lru_cache(maxsize=256)
def _parse_file(project_id: str, path: str, content: str):
    # The project belongs in the key. Cache neither permission decisions nor a moving Git head.
    return load_zone_c(path, content)


def parse_file(project_id: str, path: str, content: str):
    """Reuse only small, committed YAML parses. All editing and projection code owns its copy."""
    if len(content) > 4096 or path.endswith(".md"):
        return load_zone_c(path, content)
    return deepcopy(_parse_file(project_id, path, content))


def load_documents(rows):
    return {r.file_path: parse_file(r.project_id, r.file_path, r.yaml_content) for r in rows}


def load_baseline_file_records(session: Session, project_id: str) -> dict[str, BaselineFileRecord]:
    query = (
        select(ZoneCFile)
        .filter_by(project_id=project_id)
        .options(load_only(ZoneCFile.file_path, ZoneCFile.yaml_content, ZoneCFile.commit_sha))
    )
    return {
        r.file_path: BaselineFileRecord(
            r.file_path,
            r.yaml_content,
            r.commit_sha,
            parse_file(project_id, r.file_path, r.yaml_content),
        )
        for r in session.scalars(query)
    }


def base_c_commit(
    session: Session, project: Project, files: dict[str, BaselineFileRecord] | None = None
) -> str:
    """Prefer Git HEAD, then the newest ledger record, then the imported file versions."""
    if project.git_head:
        return project.git_head
    latest = session.scalar(
        select(ZoneCCommit.commit_sha)
        .filter_by(project_id=project.project_id)
        .order_by(ZoneCCommit.created_at.desc(), ZoneCCommit.commit_id.desc())
        .limit(1)
    )
    if latest is not None:
        return latest
    if files is None:
        rows = session.scalars(
            select(ZoneCFile)
            .filter_by(project_id=project.project_id)
            .options(load_only(ZoneCFile.file_path, ZoneCFile.commit_sha))
        )
        versions = sorted((r.file_path, r.commit_sha) for r in rows)
    else:
        versions = sorted((path, row.commit_sha or "") for path, row in files.items())
    if not versions:
        return "empty_tree"
    return hashlib.sha256(json.dumps(versions, separators=(",", ":")).encode()).hexdigest()[:16]
