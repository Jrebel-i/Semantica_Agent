"""Build identity and frontend-backend version verification."""

import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ValidationError

from semantica_agent.config import Settings


class WebBuildMeta(BaseModel):
    """Build manifest emitted by the frontend Vite build."""

    app_version: str
    git_sha: str
    build_id: str
    bundle_hash: str
    built_at: str
    entry_files: list[str] = []


class BuildIdentity(BaseModel):
    """Combined backend, migration, and frontend build identity."""

    app_version: str
    git_sha: str
    build_id: str
    migration_head: str
    web_build: WebBuildMeta | None = None
    build_aligned: bool
    alignment_status: Literal["aligned", "mismatch", "web_manifest_missing"]
    alignment_reason: str


def read_web_build_meta(static_dir: Path | None) -> tuple[WebBuildMeta | None, str | None]:
    """Read and validate dist/build-meta.json without treating invalid JSON as empty."""
    if static_dir is None:
        return None, "static_dir is not configured"
    manifest_path = static_dir / "build-meta.json"
    if not manifest_path.is_file():
        return None, "build-meta.json is missing"
    try:
        raw = manifest_path.read_text(encoding="utf-8")
        parsed = json.loads(raw)
        return WebBuildMeta.model_validate(parsed), None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValidationError):
        return None, "build-meta.json is unreadable or invalid"


def resolve_build_identity(settings: Settings, migration_head: str) -> BuildIdentity:
    """Compare backend build identity with frontend build manifest."""
    web_build, read_error = read_web_build_meta(settings.static_dir)
    backend_build_id = settings.resolved_build_id

    if web_build is None:
        return BuildIdentity(
            app_version=settings.app_version,
            git_sha=settings.git_sha,
            build_id=backend_build_id,
            migration_head=migration_head,
            web_build=None,
            build_aligned=False,
            alignment_status="web_manifest_missing",
            alignment_reason=read_error or "Frontend build manifest unavailable",
        )

    mismatches: list[str] = []
    if web_build.build_id != backend_build_id:
        mismatches.append(f"build_id mismatch (api={backend_build_id}, web={web_build.build_id})")
    if web_build.app_version != settings.app_version:
        mismatches.append(
            f"app_version mismatch (api={settings.app_version}, web={web_build.app_version})"
        )
    if not web_build.bundle_hash.strip():
        mismatches.append("web bundle_hash is empty")

    if mismatches:
        return BuildIdentity(
            app_version=settings.app_version,
            git_sha=settings.git_sha,
            build_id=backend_build_id,
            migration_head=migration_head,
            web_build=web_build,
            build_aligned=False,
            alignment_status="mismatch",
            alignment_reason="; ".join(mismatches),
        )

    return BuildIdentity(
        app_version=settings.app_version,
        git_sha=settings.git_sha,
        build_id=backend_build_id,
        migration_head=migration_head,
        web_build=web_build,
        build_aligned=True,
        alignment_status="aligned",
        alignment_reason="API and Web assets share matching build_id and bundle_hash",
    )
