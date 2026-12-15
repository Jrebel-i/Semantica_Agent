"""Read verifiable S07 release records in deterministic order."""

import json
import re
from time import monotonic

from semantica_agent.modules.documents.parser import _MD_TABLE_SEP_RE

from . import frozen_sources

OUTLINE = "browse_md_outlines"
GREP = "grep_zone_a_markdown"
SEARCH = "search_project_knowledge"
READ = "read_doc_section"
BUNDLE = "get_zone_c_entity_bundle"
SCAN_UNITS = 128
SCAN_SECONDS = 1.0


def candidates(view, tool, query, zone):
    m = view.manifest
    required = {OUTLINE: "A", READ: "A", GREP: "A", BUNDLE: "C"}.get(tool, zone)
    chunks = {}
    for chunk in m["chunks"]:
        area = chunk["zone"]
        if required and area != required:
            continue
        ref = chunk["source"]
        if area == "A":
            if not view.a_recall_enabled:
                continue
            if tool == READ and query != ref:
                continue
            if tool == OUTLINE and not m["documents"][chunk["doc_id"]]["file_path"].startswith(
                query
            ):
                continue
        if area == "B" and not m["b_version"]:
            raise frozen_sources._unavailable()
        # A long physical line is one candidate even when it spans multiple index chunks.
        key = (ref, chunk.get("start_line") if tool == SEARCH else None)
        chunks.setdefault(key, chunk)

    def order(c):
        path = m["documents"][c["doc_id"]]["file_path"] if c["zone"] == "A" else ""
        return (
            c["source"].casefold() != query.casefold() if tool == SEARCH else False,
            c["zone"],
            path,
            c.get("doc_id", ""),
            c.get("start_line", 0),
            c["source"],
        )

    return sorted(chunks.values(), key=order)


def _bundle(node):
    ref = node["id"]
    for name, value in sorted(node["payload"].items()):
        text = json.dumps(value, ensure_ascii=False, sort_keys=True)
        yield dict(ref=ref, field=name, text=text, atomic=name in ("table_ref", "table_fqn"))
    for link in node.get("sources", []):
        yield dict(ref=ref, reference="source", text=link)
    for link in node.get("reverse_refs", []):
        yield dict(ref=ref, reference="reverse", text=link)


def _lines(lines, chunk, node, begin):
    first = chunk["start_line"] - 1
    header = None
    for idx in range(first, node["end_line"]):
        line = lines[idx]
        text = line["text"]
        if line["section_id"] != chunk["section_id"]:
            raise frozen_sources._unavailable()
        if "|" not in text:
            header = None
        elif idx > first and _MD_TABLE_SEP_RE.match(text):
            header = lines[idx - 1]["text"]
        if idx - first >= begin:
            item = dict(ref=chunk["source"], line=idx + 1, offset=0, text=text)
            if header:
                item["table_header"] = header
            yield (idx - first, item)


def _grep(lines, chunk, node, begin, pattern):
    # Each unit scans at most 4096 characters plus overlap for a boundary-spanning term.
    base = 0
    for idx in range(chunk["start_line"] - 1, node["end_line"]):
        line = lines[idx]
        if line["section_id"] != chunk["section_id"]:
            raise frozen_sources._unavailable()
        text = line["text"]
        # Positions count physical characters and a separator per line. A hit
        # advances only through the matched term, even when its context overlaps.
        start = max(0, begin - base)
        while start <= len(text):
            match = pattern.search(text, start, start + 4096 + 512)
            if not match or match.start() >= start + 4096:
                yield base + start, None
                start += 4096
                continue
            yield (
                base + start,
                dict(
                    doc_id=chunk["doc_id"],
                    ref=chunk["source"],
                    line=idx + 1,
                    offset=match.start(),
                    text=text[match.start() : match.end() + 80],
                ),
            )
            start = match.end()
        base += len(text) + 1


def rows(db, view, tool, query, ordered, start):
    m = view.manifest
    nodes = {node["id"]: node for node in m["graph"]}
    cache = {}
    pattern = re.compile("|".join(map(re.escape, query.split())), re.I) if tool == GREP else None
    deadline = monotonic() + SCAN_SECONDS
    scanned = 0
    for i in range(start[0], len(ordered)):
        if scanned >= SCAN_UNITS or scanned and monotonic() >= deadline:
            yield (i, 0), None
            return
        begin = start[1] if i == start[0] else 0
        chunk = ordered[i]
        ref = chunk["source"]
        node = nodes[ref]
        area = chunk["zone"]
        if area == "A":
            mentions = m["mentions"] if tool == SEARCH else []
            text, details = frozen_sources._document(db, view, chunk, node, mentions, cache)
            if tool == OUTLINE:
                yield (
                    (i, 0),
                    dict(
                        ref=ref,
                        path=details["path"],
                        title=node["title"],
                        start_line=node["start_line"],
                        end_line=node["end_line"],
                    ),
                )
                scanned += 1
                continue
            if tool in (GREP, READ):
                lines = cache[chunk["doc_id"]]["lines"]
                pieces = (
                    _grep(lines, chunk, node, begin, pattern)
                    if tool == GREP
                    else _lines(lines, chunk, node, begin)
                )
                for j, item in pieces:
                    if scanned >= SCAN_UNITS or scanned and monotonic() >= deadline:
                        yield (i, j), None
                        return
                    scanned += 1
                    if item is not None:
                        yield (i, j), item
                continue
            chunk = dict(chunk, id=chunk["id"].rsplit(":", 1)[0] + ":0", text=text)
        else:
            details = frozen_sources._symbol(node)
            text = json.dumps(details.get("payload", details), ensure_ascii=False, sort_keys=True)
            version = m["b_version" if area == "B" else "c_commit"]
            chunk = dict(chunk, text=text, version_id=version)
        scanned += 1
        fields = (ref, details["path"], node.get("title", ""), node.get("name", ""), text)
        if not any(query.strip().casefold() in field.casefold() for field in fields):
            continue
        if tool == BUNDLE:
            for j, item in enumerate(_bundle(node)):
                if j >= begin:
                    yield (i, j), item
        else:
            yield (i, 0), frozen_sources._item(view, chunk, details)
