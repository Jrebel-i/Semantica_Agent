from __future__ import annotations

import json
import re
from dataclasses import dataclass

from .batches import Piece, Record, _context, _largest_fit
from .migrator import DualModelCallError
from .parser import _MD_TABLE_SEP_RE


@dataclass(frozen=True)
class SpanUnit:
    source_id: str
    section_id: str
    start_line: int
    end_line: int
    start_offset: int | None
    end_offset: int | None
    text: str
    lines: list[Record]
    header: Record | None

    def wire(self, *, blind=False):
        data = dict(
            source_id=self.source_id,
            section_id=self.section_id,
            start_line=self.start_line,
            end_line=self.end_line,
            text=self.text,
        )
        if not blind:
            data.update(start_offset=self.start_offset, end_offset=self.end_offset)
        return data

    def contains(self, start, end):
        return self.start_line <= start <= end <= self.end_line


@dataclass(frozen=True)
class SemanticPiece(Piece):
    initial_fence: str | None = None


def _next_fence(text, fence):
    if fence:
        return None if text.startswith(fence) and not text.strip(fence[0]) else fence
    marker = re.match(r"(`{3,}|~{3,})", text)
    return marker[1] if marker else None


def group_spans(piece: Piece, number: int, *, initial_fence=None) -> list[SpanUnit]:
    spans = []
    rows = []
    size = 0
    kind = None
    fence = initial_fence or getattr(piece, "initial_fence", None)
    header = next((r for r in piece.context if r["kind"] == "table_header"), None)

    def flush():
        if rows:
            first, last = rows[0], rows[-1]
            spans.append(
                SpanUnit(
                    f"p{number}_s{len(spans) + 1}",
                    first["section_id"],
                    first["line_no"],
                    last["line_no"],
                    first.get("start_offset"),
                    last.get("end_offset"),
                    "\n".join(r["text"] for r in rows),
                    rows.copy(),
                    header if kind == "table" else None,
                )
            )
            rows.clear()

    for i, row in enumerate(piece.lines):
        text = row["text"].strip()
        if not text:
            flush()
            header = None
            continue
        next_fence = _next_fence(text, fence)
        if fence or next_fence:
            if not fence:
                flush()
            fence = next_fence
            current = "code"
        elif re.match(r"#{1,6}\s", text):
            current = "heading"
        elif "|" in text:
            current = "table"
        elif re.match(r"(?:[-+*]|\d+[.)])\s", text):
            current = "list"
        else:
            current = "paragraph"
        length = len(row["text"].encode()) + 1
        if rows and (
            current != kind
            or current == "heading"
            or row["section_id"] != rows[0]["section_id"]
            or size + length > 2000
            or len(rows) >= (6 if current == "table" else 12)
        ):
            flush()
        if current != "table":
            header = None
        elif i + 1 < len(piece.lines) and _MD_TABLE_SEP_RE.match(piece.lines[i + 1]["text"]):
            flush()
            header = dict(row, kind="table_header")
        kind = current
        size = (size if rows else 0) + length
        rows.append(row)
    flush()
    return spans


def source_payload(piece, spans, *, blind=False):
    context = {r["line_no"]: r for r in piece.context}
    for span in spans:
        if span.header and not any(
            s.contains(span.header["line_no"], span.header["line_no"]) for s in spans
        ):
            context[span.header["line_no"]] = span.header
    return dict(spans=[s.wire(blind=blind) for s in spans], context=list(context.values()))


def partition(lines, sections, limit, preflight):
    if (
        not lines
        or not isinstance(lines, list)
        or not isinstance(sections, list)
        or not sections
        or any(
            not isinstance(s, dict) or not {"level", "start_line", "title"} <= s.keys()
            for s in sections
        )
        or any(
            not isinstance(r, dict)
            or r.get("line_no") != n
            or not r.get("section_id")
            or not isinstance(r.get("text"), str)
            for n, r in enumerate(lines, 1)
        )
    ):
        raise DualModelCallError(
            stage="plan", code="SOURCE_INCOMPLETE", message="原文行号或章节不完整"
        )
    headings = {s["start_line"]: s["level"] for s in sections if s["title"] != "正文"}
    pieces = []
    crumbs = []
    header = None
    in_fence: str | None = None
    start = 0
    line_limit = min(8000, max(2000, limit // 2))

    def check(piece):
        if (
            any(len(r["text"].encode()) > line_limit for r in piece.lines)
            or len(json.dumps(piece.lines, ensure_ascii=False).encode()) > limit
        ):
            raise DualModelCallError(
                stage="plan", code="MODEL_WINDOW_EXCEEDED", message="超过分片上限"
            )
        preflight(piece, group_spans(piece, len(pieces) + 1, initial_fence=piece.initial_fence))

    def context(offset):
        refs = _context(lines, headings, start, crumbs, header, offset)
        for ref in refs:
            original = lines[ref["line_no"] - 1]
            if (
                ref["kind"] == "premise"
                and not offset
                and len(original["text"].encode()) <= line_limit
            ):
                ref.update(text=original["text"], start_offset=0)
        return refs

    while start < len(lines):
        if (
            start
            and not in_fence
            and _MD_TABLE_SEP_RE.match(lines[start]["text"])
            and "|" in lines[start - 1]["text"]
        ):
            header = lines[start - 1]
        refs = context(0)

        def whole(count, start=start, refs=refs, fence=in_fence):
            return SemanticPiece(lines[start : start + count], refs, initial_fence=fence)

        count = _largest_fit(len(lines) - start, whole, check)
        end = start + max(count, 1)
        if count:
            if end < len(lines):
                end = next(
                    (
                        i
                        for i in range(end, start, -1)
                        if i + 1 in headings or not lines[i - 1]["text"].strip()
                    ),
                    end,
                )
            piece = whole(end - start)
            check(piece)
            pieces.append(piece)
        else:
            row = lines[start]
            text = row["text"]
            if not text:
                check(whole(1))
            offset = 0
            while offset < len(text):
                refs = context(offset)

                def fragment(size, row=row, text=text, offset=offset, refs=refs, fence=in_fence):
                    return SemanticPiece(
                        [
                            dict(
                                row,
                                text=text[offset : offset + size],
                                start_offset=offset,
                                end_offset=offset + size,
                            )
                        ],
                        refs,
                        initial_fence=fence,
                    )

                size = _largest_fit(len(text) - offset, fragment, check)
                if not size:
                    check(fragment(1))
                pieces.append(fragment(size))
                offset += size
        for i in range(start, end):
            row = lines[i]
            previous = in_fence
            in_fence = _next_fence(row["text"].strip(), in_fence)
            if previous or in_fence:
                header = None
                continue
            if i + 1 in headings:
                while crumbs and headings[crumbs[-1]["line_no"]] >= headings[i + 1]:
                    crumbs.pop()
                crumbs.append(row)
            if "|" not in row["text"]:
                header = None
            elif i and _MD_TABLE_SEP_RE.match(row["text"]) and "|" in lines[i - 1]["text"]:
                header = lines[i - 1]
        start = end
    return pieces
