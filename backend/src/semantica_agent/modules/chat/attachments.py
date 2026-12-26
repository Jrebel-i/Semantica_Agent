"""Draft files are owned via the parent chat and consumed once on send."""

import json
import struct
import zlib
from base64 import b64encode
from datetime import datetime
from hashlib import sha256
from uuid import uuid4

from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict
from sqlalchemy import DateTime, ForeignKey, String, func, select
from sqlalchemy.orm import Mapped, mapped_column

from semantica_agent.core.errors import AppError
from semantica_agent.db.base import Base
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.usecases import _utc_now
from semantica_agent.modules.workspace.models import PersonalSkill
from semantica_agent.modules.workspace.packaging import normalize_skill_relpath

from .pi_runner import context_sha256, turn_files

MAX_FILE = 256 * 1024
_CONTROLS = bytes(c for c in range(32) if c not in b"\r\n\t")


class Draft(Base):
    __tablename__ = "chat_attachments"
    attachment_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    session_id: Mapped[str] = mapped_column(
        ForeignKey("chat_sessions.session_id", ondelete="CASCADE"), index=True
    )
    filename: Mapped[str] = mapped_column(String(128))
    media_type: Mapped[str] = mapped_column(String(32))
    size_bytes: Mapped[int]
    sha256: Mapped[str] = mapped_column(String(64))
    content: Mapped[bytes]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class AttachmentItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    attachment_id: str
    filename: str
    media_type: str
    size_bytes: int


class Drafts(BaseModel):
    items: list[AttachmentItem]


def invalid():
    return AppError.invalid("CHAT_ATTACHMENT_INVALID", "附件格式、内容或名称不支持")


def missing():
    return AppError.not_found("CHAT_ATTACHMENT_NOT_FOUND", "本会话中不存在该附件")


def create(db, chat, name, content):
    chat.require_active()
    if (
        not name
        or len(name) > 128
        or len(name.encode()) > 255
        or ":" in name
        or not name.isprintable()
        or "/" in name
        or "\\" in name
        or name.startswith(".")
    ):
        raise invalid()
    if not content or len(content) > MAX_FILE:
        raise invalid()
    media, content = validated(name, content)
    count, size = db.execute(
        select(func.count(), func.sum(Draft.size_bytes)).where(Draft.session_id == chat.session_id)
    ).one()
    if count >= 5 or (size or 0) + len(content) > 2 * MAX_FILE:
        raise AppError(
            status_code=413,
            code="CHAT_ATTACHMENT_LIMIT",
            message="每个会话最多暂存五个附件，共 512 KiB",
        )
    draft = Draft(
        attachment_id=uuid4().hex,
        session_id=chat.session_id,
        filename=name,
        media_type=media,
        content=content,
        size_bytes=len(content),
        sha256=sha256(content).hexdigest(),
        created_at=_utc_now(),
    )
    db.add(draft)
    return AttachmentItem.model_validate(draft)


def require_vision(pool, config):
    for runner in pool.runners:
        if runner.agent_id == config.agent_runner and config.model_id in runner.selected_model_ids:
            if any(m.model_id == config.model_id and m.vision_supported for m in runner.models):
                return
    raise AppError.invalid("CHAT_VISION_REQUIRED", "请切换到支持图片的模型或移除图片")


def _png(blob):
    """Bounded 8-bit non-interlaced PNG subset. Retain only required rendering chunks."""
    if not blob.startswith(b"\x89PNG\r\n\x1a\n"):
        raise invalid()
    pos = 8
    kept = bytearray(blob[:pos])
    compressed = bytearray()
    line = height = 0
    while pos + 12 <= len(blob):
        size = int.from_bytes(blob[pos : pos + 4])
        end = pos + 12 + size
        chunk = blob[pos + 4 : pos + 8]
        if end > len(blob) or zlib.crc32(blob[pos + 4 : end - 4]) != int.from_bytes(
            blob[end - 4 : end]
        ):
            raise invalid()
        data = blob[pos + 8 : end - 4]
        if pos == 8:
            if chunk != b"IHDR" or size != 13:
                raise invalid()
            width, height, depth, color, compression, filtering, interlace = struct.unpack(
                ">IIBBBBB", data
            )
            channels = {0: 1, 2: 3, 4: 2, 6: 4}.get(color)
            if (
                not channels
                or depth != 8
                or not 0 < width <= 2048
                or not 0 < height <= 2048
                or compression
                or filtering
                or interlace
            ):
                raise invalid()
            line = width * channels + 1
        elif chunk == b"IDAT":
            compressed.extend(data)
        elif chunk == b"IEND" and size == 0 and end == len(blob):
            decoder = zlib.decompressobj()
            try:
                raw = decoder.decompress(compressed, line * height + 1)
            except zlib.error:
                raise invalid() from None
            if (
                not decoder.eof
                or decoder.unused_data
                or len(raw) != line * height
                or any(v > 4 for v in raw[::line])
            ):
                raise invalid()
            return bytes(kept) + blob[pos:end]
        elif chunk in {b"pHYs", b"tIME", b"gAMA", b"sRGB", b"cHRM", b"tEXt", b"iTXt", b"iCCP"}:
            pos = end
            continue
        else:
            raise invalid()
        kept.extend(blob[pos:end])
        pos = end
    raise invalid()


def validated(name, content):
    ext = name.rpartition(".")[2].lower()
    if ext == "png":
        return "image/png", _png(content)
    media = {"txt": "text/plain", "md": "text/markdown", "csv": "text/csv"}.get(ext)
    if not media or "." not in name:
        raise invalid()
    try:
        text = content.decode("utf-8-sig")
    except UnicodeError:
        raise invalid() from None
    # UTF-8 multibyte sequences cannot contain an ASCII control byte.
    if not text or text.isspace() or any(c in content for c in _CONTROLS):
        raise invalid()
    return media, content


def _skill_files(skill):
    try:
        entries = json.loads(skill.files_json)
        files = {}
        for entry in entries:
            name = normalize_skill_relpath(entry["path"])
            text = (
                skill.skill_md_content
                if name == "SKILL.md"
                else (entry.get("full_text") or entry["preview_text"])
            )
            if (
                not isinstance(text, str)
                or "\x00" in text
                or not entry["is_text"]
                or name in files
                or len(text.encode()) != entry["size_bytes"]
                or sha256(text.encode()).hexdigest() != entry["sha256"]
            ):
                raise ValueError
            files[name] = text
        material = "|".join(f"{e['path']}:{e['sha256']}" for e in entries)
        if (
            "SKILL.md" not in files
            or sum(len(t.encode()) for t in files.values()) != skill.total_size_bytes
            or sha256(material.encode()).hexdigest() != skill.content_sha256
        ):
            raise ValueError
        return files
    except (ValueError, TypeError, KeyError, AttributeError):
        raise AppError.invalid(
            "CHAT_SKILL_INCOMPLETE", "请重新上传完整的 UTF-8 文本技能包"
        ) from None


def turn_metadata(files, skills, *, digests=False):
    """Only the persisted manifest carries digests. Neither view contains file bodies."""
    file_keys = ("attachment_id", "filename", "media_type", "size_bytes")
    skill_keys = ("skill_id", "name", "version")
    if digests:
        file_keys += ("sha256",)
        skill_keys += ("content_sha256",)
    return dict(
        attachments=[{k: row[k] for k in file_keys} for row in files],
        skills=[{k: row[k] for k in skill_keys} for row in skills],
    )


def consume(db, chat, actor, pool, payload):
    ids = payload.attachments
    selected = payload.active_personal_skill_ids
    if len(ids) != len(set(ids)) or len(selected) != len(set(selected)):
        raise invalid()
    expected = payload.active_personal_skill_versions
    if expected is not None and set(expected) != set(selected):
        raise invalid()
    attachments = []
    drafts = {}
    if ids:
        rows = db.scalars(
            select(Draft)
            .where(Draft.session_id == chat.session_id, Draft.attachment_id.in_(ids))
            .order_by(Draft.attachment_id)
            .with_for_update()
        )
        drafts = {row.attachment_id: row for row in rows}
    for aid in ids:
        if not (draft := drafts.get(aid)):
            raise missing()
        if draft.media_type == "image/png":
            require_vision(pool, payload)
        if draft.sha256 != sha256(draft.content).hexdigest() or draft.size_bytes != len(
            draft.content
        ):
            raise invalid()
        attachments.append(
            dict(
                **AttachmentItem.model_validate(draft).model_dump(),
                sha256=draft.sha256,
                content_b64=b64encode(draft.content).decode(),
            )
        )
        db.delete(draft)
    skills = load_skills(db, chat, actor, selected, expected, attachments)
    manifest = dict(
        sha256=context_sha256(attachments, skills),
        **turn_metadata(attachments, skills, digests=True),
    )
    return tuple(attachments), skills, manifest


def load_skills(db, chat, actor, selected, expected, attachments=()):
    """Lock and check selected versions before fetching their contents, including on resume."""
    if not selected and not attachments:
        return ()
    skills = []
    if selected:
        require_permission(actor, "personal:workspace")
        selected_skills = (
            select(PersonalSkill)
            .where(
                PersonalSkill.owner_user_id == chat.owner_user_id,
                PersonalSkill.enabled.is_(True),
                PersonalSkill.skill_id.in_(selected),
            )
            .order_by(PersonalSkill.skill_id)
        )
        rows = db.execute(
            selected_skills.with_only_columns(
                PersonalSkill.skill_id, PersonalSkill.version, PersonalSkill.total_size_bytes
            ).with_for_update()
        ).all()
        if len(rows) != len(selected):
            raise AppError.not_found("CHAT_SKILL_NOT_FOUND", "本人已启用技能中不存在该项")
        if sum(skill.total_size_bytes for skill in rows) > MAX_FILE:
            raise AppError(
                status_code=413, code="CHAT_SKILL_LIMIT", message="技能合计不能超过 256 KiB"
            )
        if expected is not None and any(expected[s.skill_id] != s.version for s in rows):
            raise AppError.conflict("CHAT_SKILL_CHANGED", "技能版本已变化，请重新选择")
        owned = db.scalars(selected_skills).all()
        if [(s.skill_id, s.version) for s in owned] != [(s.skill_id, s.version) for s in rows]:
            raise AppError.conflict("CHAT_SKILL_CHANGED", "技能版本已变化，请重新选择")
        for skill in owned:
            skills.append(
                dict(
                    skill_id=skill.skill_id,
                    name=skill.name,
                    version=skill.version,
                    content_sha256=skill.content_sha256,
                    files=_skill_files(skill),
                )
            )
    try:
        turn_files(attachments, skills)
    except (KeyError, ValueError, TypeError):
        raise AppError.invalid("CHAT_INPUT_INVALID", "附件或技能包无法安全装配") from None
    return tuple(skills)


class UploadRoute(APIRoute):
    """Reject oversized multipart requests before the framework spools files."""

    def get_route_handler(self):
        original = super().get_route_handler()

        async def limited(request):
            sizes = request.headers.getlist("content-length")
            if (
                len(sizes) != 1
                or len(sizes[0]) > 10
                or not sizes[0].isascii()
                or not sizes[0].isdigit()
                or int(sizes[0]) > MAX_FILE + 8192
                or "transfer-encoding" in request.headers
            ):
                raise AppError(
                    status_code=413, code="CHAT_UPLOAD_LIMIT", message="请按单文件上限上传附件"
                )
            async with request.form() as form:
                if len(form.multi_items()) != 1:
                    raise invalid()
                return await original(request)

        return limited
