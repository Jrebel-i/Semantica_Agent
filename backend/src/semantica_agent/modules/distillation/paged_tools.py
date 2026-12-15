"""Server-side S16 tools. Cursors are coordinates, never grants or evidence."""

import base64
import hmac
import json
import re
import struct

from sqlalchemy.orm import Session

from semantica_agent.core.errors import AppError
from semantica_agent.modules.builds.views import _exclude_withdrawn
from semantica_agent.modules.documents.parser import ParsedLine, scan_sensitive_content
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.usecases import resolve_job_actor
from semantica_agent.request_budget import BudgetError

from . import frozen_sources
from .page_rows import BUNDLE, GREP, OUTLINE, READ, SEARCH, candidates, rows

LIMITS = {OUTLINE: 1200, GREP: 1500, SEARCH: 2000, READ: 2500, BUNDLE: 2500}
COUNTS = {OUTLINE: 20, GREP: 20, SEARCH: 10, READ: 120, BUNDLE: 5}


def _cap(tool, remaining, reserved):
    if any(type(v) is not int or v <= 0 for v in (remaining, reserved)):
        raise BudgetError("没有可用的工具额度")
    return min(LIMITS[tool], remaining, reserved)


def _size(data):
    return len(json.dumps(data, ensure_ascii=False).encode())


def search_evidence(
    engine, settings, *, reader, user_id, frozen, query, zone, offset=0, remaining, reserved
):
    """Legacy S11 investigation only accepts complete evidence from its trusted reader."""
    cap = _cap(SEARCH, remaining, reserved)
    result = reader.load_sources(
        engine,
        settings,
        user_id=user_id,
        frozen=frozen,
        query=query,
        zone=zone,
        offset=offset,
        limit=COUNTS[SEARCH],
        max_bytes=cap,
    )
    nxt = result["next_offset"]
    if (
        (nxt is not None and nxt <= offset)
        or len(result["items"]) > COUNTS[SEARCH]
        or _size(result) > cap
    ):
        raise BudgetError("完整证据无法装入本页")
    return result


def _cursor(key, position):
    raw = struct.pack(">III", *position)
    return base64.urlsafe_b64encode(raw + hmac.digest(key, raw, "sha256")[:18]).decode()


def _start(key, cursor):
    if cursor is None:
        return (0, 0, 0)
    if not isinstance(cursor, str) or len(cursor) != 40 or not cursor.isascii():
        raise frozen_sources._unavailable()
    try:
        position = struct.unpack(">III", base64.urlsafe_b64decode(cursor)[:12])
    except (ValueError, struct.error):
        raise frozen_sources._unavailable() from None
    if not hmac.compare_digest(cursor, _cursor(key, position)):
        raise frozen_sources._unavailable()
    return position


# Published physical names may also occur in nested C fields or formulas.
_FQN = re.compile(r"(?<![a-zA-Z0-9_])(?:[a-zA-Z0-9_]+\.){2}[a-zA-Z0-9_]+")


def _fragment(item, start, end):
    text = item["text"][start:end]
    partial = dict(item, text=text, offset=start, partial=True)
    if "anchor" in item:
        # Partial text can locate evidence but cannot establish a complete rule.
        partial["anchor"] = dict(item["anchor"], excerpt=text[:400])
        for field in ("mentions", "columns", "grain_candidates", "payload"):
            partial.pop(field, None)
    return partial


def _pack(stream, key, start, tool, cap, degraded):
    items = []
    page = dict(items=items, next_cursor=None, has_more=False, untrusted=True)
    if degraded:
        page["limitation"] = "索引无法核验，按同版原文检索"
    if _size(page) > cap:
        raise BudgetError("工具返回头超过可用额度")

    def more(position):
        if position <= start or _size(page) > cap:
            raise BudgetError("本页无法推进")
        page.update(next_cursor=_cursor(key, position), has_more=True)
        if _size(page) > cap:
            raise BudgetError("没有续页空间")
        return page

    # Reserve the fixed-width cursor when the stream may continue.
    def fits(item):
        return _size(dict(page, items=[*items, item], next_cursor="0" * 40, has_more=True)) <= cap

    for (i, j), item in stream:
        if item is None or len(items) >= COUNTS[tool]:
            return more((i, j, 0))
        if scan_sensitive_content(
            [ParsedLine(1, json.dumps(item, ensure_ascii=False), "evidence")]
        ):
            raise frozen_sources._unavailable()
        offset = start[2] if (i, j) == start[:2] else 0
        if not offset and fits(item):
            items.append(item)
            continue
        if items:
            return more((i, j, 0))
        if tool not in (READ, SEARCH, BUNDLE) or item.get("reference") or item.get("atomic"):
            raise BudgetError("本页放不下单条定位信息")
        text = item["text"]
        low, high = offset, min(len(text), offset + cap)
        while low < high:
            end = (low + high + 1) // 2
            if fits(_fragment(item, offset, end)):
                low = end
            else:
                high = end - 1
        if tool == BUNDLE and low < len(text):
            for match in _FQN.finditer(text, offset):
                if match.start() >= low:
                    break
                if match.end() > low:
                    low = match.start()
                    break
        if low == offset:
            raise BudgetError("本页放不下单个分片")
        items.append(_fragment(item, offset, low))
        if low < len(text):
            return more((i, j, low))
    return page


def read_page(
    engine,
    settings,
    *,
    user_id,
    frozen,
    execution_id,
    tool,
    query="",
    zone=None,
    cursor=None,
    remaining,
    reserved,
):
    """Read one untrusted page under an existing server reservation, with fresh authorization."""
    if (
        not isinstance(tool, str)
        or tool not in LIMITS
        or not isinstance(query, str)
        or len(query) > 512
        or not isinstance(execution_id, str)
        or not execution_id.strip()
        or zone not in (None, "A", "B", "C")
        or (zone and tool != SEARCH)
        or tool in (GREP, READ)
        and not query.strip()
        or tool == GREP
        and len(query.split()) > 8
    ):
        raise frozen_sources._unavailable()
    cap = _cap(tool, remaining, reserved)
    pid = frozen["project_id"]
    with Session(engine) as db:
        actor = resolve_job_actor(db, user_id=user_id, job_id=execution_id)
        require_permission(actor, "distill:manage", project_id=pid)
        args = (engine, settings, pid, user_id, frozen["release_id"], frozen["backend"])
        degraded = False
        try:
            binding, view = frozen_sources._read(*args)
        except AppError as exc:
            if tool != SEARCH or exc.code != "RELEASE_UNAVAILABLE":
                raise
            if frozen["backend"] == "postgresql":
                from semantica_agent.modules.builds.pg_retention import pin_release

                pin_release(db, user_id, pid, frozen["release_id"], permission="ask:chat")
            degraded = True
            binding, view = frozen_sources._read(*args, source_only=True)
        if binding != frozen or zone == "B" and not binding["b_snapshot_ref"]:
            raise frozen_sources._unavailable()
        inputs = view.manifest
        if view.a_recall_enabled and inputs["documents"]:
            _exclude_withdrawn(db, pid, inputs)
        ordered = candidates(view, tool, query, zone)
        # Bind runtime exclusions as well as the immutable publication and sorting version.
        scope = [
            "s16-pages-v1",
            user_id,
            execution_id,
            binding,
            tool,
            query,
            zone,
            [c["id"] for c in ordered],
        ]
        key = hmac.digest(
            settings.auth_secret_key.encode(), json.dumps(scope, sort_keys=True).encode(), "sha256"
        )
        start = _start(key, cursor)
        stream = rows(db, view, tool, query, ordered, start)
        return _pack(stream, key, start, tool, cap, degraded)
