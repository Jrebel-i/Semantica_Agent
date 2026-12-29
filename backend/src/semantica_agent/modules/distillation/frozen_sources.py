"""Read only verified S07 release members. Never resolve a model-supplied path."""

import json
from bisect import bisect_left
from collections import defaultdict
from hashlib import sha256

from sqlalchemy.orm import Session

from semantica_agent.core.errors import AppError
from semantica_agent.modules.builds.views import _exclude_withdrawn, read_release
from semantica_agent.modules.documents.parser import ParsedLine, scan_sensitive_content
from semantica_agent.modules.documents.snapshots import verified_payload

from .usecases import EvidenceAnchorInput


def _unavailable():
    return AppError.conflict("FROZEN_SOURCE_UNAVAILABLE", "冻结证据不可用，请重新核对发布版本")


def _read(engine, settings, project_id, user_id, release_id, backend, *, source_only=False):
    if not release_id or backend != "postgresql":
        raise _unavailable()
    if source_only:
        # Only used to scan the sealed manifest without consulting its search index.
        from semantica_agent.modules.builds.views import _read as read_manifest

        view = read_manifest(
            engine,
            settings,
            project_id,
            user_id,
            release_id,
            permission="ask:chat",
            source_only=True,
        )
    else:
        view = read_release(engine, settings, project_id, user_id=user_id, release_id=release_id)
    m = view.manifest
    kind = m["policy"]["project_type"]
    if (
        view.storage_backend != backend
        or m["project_id"] != project_id
        or kind not in ("knowledge_only", "warehouse")
        or bool(m["b_version"]) != (kind == "warehouse")
        or not m["a_version"]
        or not m["c_commit"]
        or not view.manifest_digest
    ):
        raise _unavailable()
    frozen = dict(
        project_id=project_id,
        release_id=release_id,
        backend=backend,
        project_type=kind,
        a_snapshot_ref=m["a_version"],
        b_snapshot_ref=m["b_version"],
        base_c_commit=m["c_commit"],
        manifest_digest=view.manifest_digest,
    )
    return frozen, view


def freeze_sources(engine, settings, *, user_id, project_id, release_id, backend):
    return _read(engine, settings, project_id, user_id, release_id, backend)[0]


def _document(db, view, chunk, node, mentions, cache):
    doc = chunk["doc_id"]
    meta = view.manifest["documents"][doc]
    version = chunk["version_id"]
    if doc not in cache:
        cache.clear()  # Keep at most one complete document in memory.
        cache[doc] = verified_payload(db, view.project_id, doc, version, meta["snapshot_sha256"])
    data = cache[doc]
    first, last = chunk["start_line"], chunk["end_line"]
    lines = data["lines"][first - 1 : last]
    original = "\n".join(line["text"] for line in lines)
    offset = int(chunk["id"].rsplit(":", 1)[1])
    if (
        meta["version_id"] != version
        or data["parser_version"] != meta["parser_version"]
        or data["content_sha256"] != meta["content_sha256"]
        or len(lines) != last - first + 1
        or any(line["section_id"] != chunk["section_id"] for line in lines)
        or not original.startswith(chunk["text"], offset)
    ):
        raise _unavailable()
    fields = (
        "mention_id",
        "normalized_term",
        "mention_role",
        "summary_claim",
        "business_domain",
        "applicable_scope",
        "effective_from",
        "effective_to",
        "source_authority",
        "statement_type",
        "start_line",
        "end_line",
        "unresolved_terms",
        "grain",
        "unit",
        "object",
    )
    relevant = [
        {k: m[k] for k in fields if k in m}
        for m in mentions
        if m["doc_id"] == doc and first <= m["start_line"] <= m["end_line"] <= last
    ]
    # A long line may span several search chunks. A match locates the line,
    # but only its complete verified text can establish a definition.
    return original, dict(
        path=meta["file_path"],
        parser_version=data["parser_version"],
        section_id=chunk["section_id"],
        title=node["title"],
        mentions=relevant,
    )


def _symbol(node):
    data = node["payload"]
    if node["zone"] == "B":
        return dict(
            path=node["id"],
            table_fqn=data["table_fqn"],
            columns=[c["name"] for c in data["columns"]],
            grain_candidates=data["grain_candidates"],
        )
    return dict(path=node["file_path"], name=node["name"], payload=data)


def _item(view, chunk, details):
    text = chunk["text"]
    ref = chunk["source"]
    evidence_id = sha256(f"{view.manifest_digest}:{chunk['id']}:{text}".encode()).hexdigest()
    anchor = EvidenceAnchorInput(
        evidence_id=evidence_id,
        source_type="zone_" + chunk["zone"].lower(),
        target_ref=ref,
        excerpt=text[:400],
        doc_id=chunk.get("doc_id"),
        version_id=chunk.get("version_id"),
        start_line=chunk.get("start_line"),
        end_line=chunk.get("end_line"),
    )
    return dict(
        zone=chunk["zone"],
        ref=ref,
        text=text,
        anchor=anchor.model_dump(exclude_none=True),
        **details,
    )


def load_sources(
    engine, settings, *, user_id, frozen, query, zone=None, offset=0, limit=8, max_bytes=8192
):
    """Offset refers to a release chunk, not a hit number. A partial item is never evidence."""
    if (
        zone not in (None, "A", "B", "C")
        or not isinstance(query, str)
        or len(query) > 512
        or any(type(v) is not int for v in (offset, limit, max_bytes))
        or offset < 0
        or not 1 <= limit <= 32
        or not 1 <= max_bytes <= 65536
    ):
        raise _unavailable()
    binding, view = _read(
        engine, settings, frozen["project_id"], user_id, frozen["release_id"], frozen["backend"]
    )
    if binding != frozen or zone == "B" and not binding["b_snapshot_ref"]:
        raise _unavailable()
    inputs = view.manifest
    # Retain the sealed positions even when the search filter removes a withdrawn doc.
    chunks = inputs["chunks"]
    positions = view.chunk_positions if view.chunk_positions is not None else range(len(chunks))
    start = bisect_left(positions, offset)
    end = min(len(chunks), start + 2048)
    refs = {c["source"] for c in chunks[start:end] if not zone or c["zone"] == zone}
    nodes = {n["id"]: n for n in inputs["graph"] if n["id"] in refs}
    by_section = defaultdict(list)
    seen_lines = set()
    cache = {}
    items = []
    remaining = max_bytes - 48
    term = query.strip().casefold()
    with Session(engine) as db:
        withdrawn = frozenset()
        if zone in (None, "A") and view.a_recall_enabled and inputs["documents"]:
            withdrawn = _exclude_withdrawn(db, view.project_id, inputs)
            for m in inputs["mentions"]:
                key = m["version_id"] + ":" + m["section_id"]
                if key in refs:
                    by_section[key].append(m)
        for index in range(start, end):
            i = positions[index]
            chunk = chunks[index]
            area = chunk["zone"]
            if zone and zone != area:
                continue
            ref = chunk["source"]
            node = nodes[ref]
            if area == "A":
                if not view.a_recall_enabled or ref in withdrawn:
                    continue
                path = inputs["documents"][chunk["doc_id"]]["file_path"]
                if not any(term in v.casefold() for v in (ref, path, node["title"], chunk["text"])):
                    continue
                group = chunk["id"].rsplit(":", 1)[0]
                if group in seen_lines:
                    continue
                if len(items) == limit:
                    return dict(items=items, next_offset=i)
                original, details = _document(db, view, chunk, node, by_section[ref], cache)
                if len(original) > remaining:
                    return dict(items=items, next_offset=i)
                chunk = dict(chunk, id=group + ":0", text=original)
                seen_lines.add(group)
            elif area == "C" or area == "B" and binding["b_snapshot_ref"]:
                # B and C use whole published symbols, not partial JSON/YAML fragments.
                if chunk["id"] != ref + ":0" and not (
                    area == "B" and chunk["id"] == ref + ":summary"
                ):
                    continue
                details = _symbol(node)
                text = json.dumps(
                    details.get("payload", details), ensure_ascii=False, sort_keys=True
                )
                fields = (ref, details["path"], node.get("name") or "", text)
                if not any(term in v.casefold() for v in fields):
                    continue
                version = binding["b_snapshot_ref" if area == "B" else "base_c_commit"]
                chunk = dict(chunk, text=text, version_id=version)
            else:
                raise _unavailable()
            item = _item(view, chunk, details)
            body = json.dumps(item, ensure_ascii=False)
            if scan_sensitive_content([ParsedLine(1, body, "evidence")]):
                raise _unavailable()
            if area == "C":
                # The complete payload already carries the canonical text. Scan both
                # representations above, then charge only what crosses the page.
                del item["text"]
                body = json.dumps(item, ensure_ascii=False)
            remaining -= len(body.encode()) + 2
            if remaining < 0 or len(items) == limit:
                return dict(items=items, next_offset=i)
            items.append(item)
    return dict(items=items, next_offset=positions[end] if end < len(chunks) else None)
