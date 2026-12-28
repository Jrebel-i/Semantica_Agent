"""Strict Skill packaging/ZIP security parser and reserved environment variable validator."""

from __future__ import annotations

import hashlib
import io
import re
import stat
import zipfile
from dataclasses import dataclass

import yaml

from semantica_agent.config import Settings
from semantica_agent.core.errors import AppError

SKILL_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}$")
ENV_VAR_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")

RESERVED_ENV_NAMES = frozenset(
    {
        "PATH",
        "HOME",
        "USER",
        "SHELL",
        "PWD",
        "TMPDIR",
        "LD_PRELOAD",
        "LD_LIBRARY_PATH",
        "PYTHONPATH",
        "NODE_OPTIONS",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "SSL_CERT_FILE",
        "DATABASE_URL",
        "REDIS_URL",
        "AUTH_SECRET_KEY",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "LITELLM_API_KEY",
        "LITELLM_SK",
        "DTB_DEV_KEY",
        "DTB_PULL_KEY",
        "PLATFORM_SK",
        "MCP_TOKEN",
        "MCP_SERVER_URL",
        "PROJECT_ID",
        "SESSION_ID",
        "USER_ID",
        "KUBERNETES_SERVICE_HOST",
        "KUBERNETES_SERVICE_PORT",
    }
)

RESERVED_ENV_PREFIXES = (
    "SEMANTICA_",
    "KUBERNETES_",
    "SDA_",
    "MCP_",
    "DTB_",
    "LITELLM_",
    "AUTH_",
    "AWS_",
    "GOOGLE_APPLICATION_",
)


@dataclass(frozen=True)
class SkillFileEntry:
    """Single validated file entry inside a personal Skill package."""

    path: str
    size_bytes: int
    sha256: str
    is_text: bool
    preview_text: str | None
    full_text: str | None = None


@dataclass(frozen=True)
class ParsedSkillPackage:
    """Normalized & security-verified Skill package ready for preview or persistence."""

    name: str
    description: str
    skill_md_content: str
    files: list[SkillFileEntry]
    total_size_bytes: int
    source_type: str
    content_sha256: str


def validate_skill_name(name: str) -> str:
    """Validate and normalize a Skill identifier."""
    if not isinstance(name, str):
        raise AppError.invalid("SKILL_INVALID_NAME", "Skill name must be a string")
    cleaned = name.strip()
    if not cleaned or ".." in cleaned or not SKILL_NAME_RE.match(cleaned):
        raise AppError.invalid(
            "SKILL_INVALID_NAME",
            f"Invalid skill name '{cleaned}': must match {SKILL_NAME_RE.pattern} without '..'",
        )
    return cleaned


def normalize_skill_relpath(raw: str) -> str:
    """Validate and normalize a relative file path inside a Skill package."""
    if not isinstance(raw, str):
        raise AppError.invalid("SKILL_INVALID_PATH", "Relative path must be a string")
    cleaned = raw.strip()
    if not cleaned or "\x00" in cleaned or any(ord(ch) < 32 for ch in cleaned):
        raise AppError.invalid(
            "SKILL_INVALID_PATH", "Skill file path contains empty or control characters"
        )
    if "\\" in cleaned or cleaned.startswith("/") or cleaned.endswith("/") or "//" in cleaned:
        raise AppError.invalid("SKILL_INVALID_PATH", f"Illegal skill relative path '{cleaned}'")
    if len(cleaned) >= 2 and cleaned[1] == ":":
        raise AppError.invalid(
            "SKILL_INVALID_PATH", f"Drive prefix not allowed in skill path '{cleaned}'"
        )
    parts = cleaned.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise AppError.invalid(
            "SKILL_INVALID_PATH", f"Path traversal or dot segment forbidden in '{cleaned}'"
        )
    return cleaned


def extract_skill_metadata(skill_md: str, *, fallback_name: str = "") -> tuple[str, str]:
    """Extract optional YAML frontmatter (`name`, `description`) and markdown summary."""
    name = ""
    description = ""
    stripped = skill_md.lstrip("\ufeff")
    lines = stripped.splitlines()
    if stripped.startswith(("---\n", "---\r\n")):
        end_idx = next((i for i, line in enumerate(lines) if i and line.strip() == "---"), None)
        if end_idx is not None:
            fm_text = "\n".join(lines[1:end_idx])
            try:
                fm_data = yaml.safe_load(fm_text)
            except (yaml.YAMLError, ValueError, AttributeError, TypeError) as exc:
                raise AppError.invalid(
                    "SKILL_INVALID_PACKAGE", "Invalid SKILL.md YAML metadata"
                ) from exc
            if isinstance(fm_data, dict):
                if isinstance(fm_data.get("name"), str):
                    name = fm_data["name"].strip()
                if isinstance(fm_data.get("description"), str):
                    description = fm_data["description"].strip()

    if not name and fallback_name:
        name = fallback_name
    if not description:
        for line in lines:
            s = line.strip()
            if s and s != "---" and not s.startswith(("name:", "description:")):
                description = s.lstrip("#").strip()[:300]
                if description:
                    break
    if not description:
        description = f"Personal skill {name or 'custom'}"
    return name, description[:500]


def build_single_skill_md_entry(
    skill_md_content: str, *, max_bytes: int = Settings.model_fields["skill_max_file_bytes"].default
) -> tuple[list[SkillFileEntry], int, str]:
    """Build normalized file list and digest for online-edited single `SKILL.md` skills."""
    raw = skill_md_content.encode("utf-8")
    if len(raw) > max_bytes:
        raise AppError.invalid("SKILL_SIZE_LIMIT_EXCEEDED", "SKILL.md exceeds max file byte limit")
    if not skill_md_content.strip():
        raise AppError.invalid("SKILL_INVALID_PACKAGE", "SKILL.md content cannot be empty")
    entry = _build_entry("SKILL.md", raw, skill_md_content)
    digest = hashlib.sha256(f"SKILL.md:{entry.sha256}".encode()).hexdigest()
    return [entry], len(raw), digest


def _build_entry(path: str, data: bytes, text: str | None = None) -> SkillFileEntry:
    if text is None:
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            pass
    return SkillFileEntry(
        path=path,
        size_bytes=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
        is_text=text is not None,
        preview_text=text[:4000] if text is not None else None,
        full_text=text if text and path != "SKILL.md" and len(text) > 4000 else None,
    )


def parse_uploaded_skill_package(
    uploaded_items: list[tuple[str, bytes]],
    *,
    settings: Settings,
    custom_name: str | None = None,
) -> ParsedSkillPackage:
    """Parse and security-scan uploaded single `SKILL.md`, multi-file directory, or `.zip`."""
    if not uploaded_items:
        raise AppError.invalid(
            "SKILL_INVALID_PACKAGE", "At least one file or .zip archive is required"
        )

    total_upload_bytes = sum(len(raw) for _, raw in uploaded_items)
    if total_upload_bytes > settings.skill_max_upload_bytes:
        raise AppError.invalid(
            "SKILL_SIZE_LIMIT_EXCEEDED",
            f"Uploaded size {total_upload_bytes} bytes exceeds limit "
            f"{settings.skill_max_upload_bytes}",
        )

    raw_map: dict[str, bytes] = {}
    wrapper_dir_hint = ""

    if len(uploaded_items) == 1 and uploaded_items[0][0].strip().lower().endswith(".zip"):
        source_type = "zip"
        zip_filename, zip_bytes = uploaded_items[0]
        wrapper_dir_hint = zip_filename.rsplit("/", 1)[-1].rsplit(".", 1)[0]
        try:
            with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
                infos = zf.infolist()
                count = sum(not i.is_dir() for i in infos)
                if not count:
                    raise AppError.invalid("SKILL_INVALID_PACKAGE", "ZIP archive contains no files")
                if count > settings.skill_max_files:
                    raise AppError.invalid(
                        "SKILL_SIZE_LIMIT_EXCEEDED",
                        f"Archive contains {count} files, exceeding limit "
                        f"{settings.skill_max_files}",
                    )
                cumulative = 0
                for info in infos:
                    mode = (info.external_attr >> 16) & 0o170000
                    if mode == stat.S_IFLNK:
                        raise AppError.invalid(
                            "SKILL_ARCHIVE_UNSAFE",
                            f"Symbolic link entry '{info.filename}' is forbidden",
                        )
                    if info.is_dir():
                        normalize_skill_relpath(info.filename.rstrip("/"))
                        continue

                    rel = normalize_skill_relpath(info.filename)
                    if rel in raw_map:
                        raise AppError.invalid(
                            "SKILL_DUPLICATE_ENTRY", f"Duplicate archive entry '{rel}'"
                        )
                    if info.file_size > settings.skill_max_file_bytes:
                        raise AppError.invalid(
                            "SKILL_SIZE_LIMIT_EXCEEDED", f"File '{rel}' exceeds max file byte limit"
                        )
                    data = zf.read(info)
                    if len(data) > settings.skill_max_file_bytes:
                        raise AppError.invalid(
                            "SKILL_SIZE_LIMIT_EXCEEDED",
                            f"Extracted file '{rel}' exceeds max file byte limit",
                        )
                    cumulative += len(data)
                    if cumulative > settings.skill_max_uncompressed_bytes:
                        raise AppError.invalid(
                            "SKILL_SIZE_LIMIT_EXCEEDED",
                            "Archive uncompressed size exceeds limit "
                            f"{settings.skill_max_uncompressed_bytes}",
                        )
                    raw_map[rel] = data
        except zipfile.BadZipFile as exc:
            raise AppError.invalid(
                "SKILL_INVALID_PACKAGE", "Invalid or corrupt ZIP archive"
            ) from exc
    else:
        source_type = (
            "directory" if len(uploaded_items) > 1 or "/" in uploaded_items[0][0] else "file"
        )
        if len(uploaded_items) > settings.skill_max_files:
            raise AppError.invalid(
                "SKILL_SIZE_LIMIT_EXCEEDED",
                f"File count {len(uploaded_items)} exceeds limit {settings.skill_max_files}",
            )
        cumulative = 0
        for raw_rel, data in uploaded_items:
            rel = normalize_skill_relpath(raw_rel)
            if rel.lower().endswith(".zip") and len(uploaded_items) > 1:
                raise AppError.invalid(
                    "SKILL_INVALID_PACKAGE", "Cannot mix .zip archives with multi-file uploads"
                )
            if rel in raw_map:
                raise AppError.invalid(
                    "SKILL_DUPLICATE_ENTRY", f"Duplicate file path '{rel}' in upload"
                )
            if len(data) > settings.skill_max_file_bytes:
                raise AppError.invalid(
                    "SKILL_SIZE_LIMIT_EXCEEDED", f"File '{rel}' exceeds max file byte limit"
                )
            cumulative += len(data)
            if cumulative > settings.skill_max_uncompressed_bytes:
                raise AppError.invalid(
                    "SKILL_SIZE_LIMIT_EXCEEDED", "Uploaded package uncompressed size exceeds limit"
                )
            raw_map[rel] = data

    # Strip single common top-level wrapper folder when SKILL.md is nested inside it
    if "SKILL.md" not in raw_map and raw_map:
        top_segments = {p.split("/", 1)[0] for p in raw_map if "/" in p}
        if len(top_segments) == 1 and all("/" in p for p in raw_map):
            prefix = next(iter(top_segments))
            wrapper_dir_hint = wrapper_dir_hint or prefix
            # Each normalized key had the same prefix, so removing it preserves uniqueness.
            raw_map = {p.split("/", 1)[1]: data for p, data in raw_map.items()}

    if "SKILL.md" not in raw_map:
        raise AppError.invalid(
            "SKILL_INVALID_PACKAGE", "Skill package must contain SKILL.md at package root"
        )

    try:
        skill_md_content = raw_map["SKILL.md"].decode("utf-8")
    except UnicodeDecodeError as exc:
        raise AppError.invalid(
            "SKILL_INVALID_PACKAGE", "SKILL.md must be valid UTF-8 text"
        ) from exc

    if not skill_md_content.strip():
        raise AppError.invalid("SKILL_INVALID_PACKAGE", "SKILL.md cannot be empty")

    entries = [
        _build_entry(path, raw_map[path], skill_md_content if path == "SKILL.md" else None)
        for path in sorted(raw_map)
    ]
    total_size = sum(e.size_bytes for e in entries)
    digest_material = "|".join(f"{e.path}:{e.sha256}" for e in entries)
    content_sha256 = hashlib.sha256(digest_material.encode("utf-8")).hexdigest()

    extracted_name, extracted_desc = extract_skill_metadata(
        skill_md_content,
        fallback_name=wrapper_dir_hint or "custom-skill",
    )
    final_name = validate_skill_name(custom_name if custom_name else extracted_name)

    return ParsedSkillPackage(
        name=final_name,
        description=extracted_desc,
        skill_md_content=skill_md_content,
        files=entries,
        total_size_bytes=total_size,
        source_type=source_type,
        content_sha256=content_sha256,
    )


def validate_env_var_key(key: str) -> str:
    """Validate syntax and protect runtime/auth/credential/project reserved variable names."""
    if not isinstance(key, str):
        raise AppError.invalid("ENV_VAR_INVALID_NAME", "Environment variable key must be a string")
    cleaned = key.strip()
    if not cleaned or not ENV_VAR_KEY_RE.match(cleaned):
        raise AppError.invalid(
            "ENV_VAR_INVALID_NAME",
            f"Invalid env var key '{cleaned}': must match {ENV_VAR_KEY_RE.pattern}",
        )
    upper = cleaned.upper()
    if upper in RESERVED_ENV_NAMES or upper.startswith(RESERVED_ENV_PREFIXES):
        raise AppError.invalid(
            "ENV_VAR_RESERVED_NAME",
            f"Environment variable '{cleaned}' is protected/reserved and cannot be overridden",
        )
    return cleaned
