from collections.abc import Sequence
from dataclasses import dataclass, replace

from semantica_agent.semantic_audit.planning import (
    SourceInterval,
    bisect_codepoint_range,
    bisect_items,
    bisect_line_range,
    verify_subdivision_disjoint,
)
from semantica_agent.semantic_audit.wire import EvidenceIndex

from .batches import Piece, Record, _largest_fit
from .migrator import DualModelCallError

MAX_PIECE_SPANS = 16
TARGET_SPAN_BYTES = 2000
DEFAULT_PIECE_BYTES = 24576
CONTEXT_BYTES_PER_SIDE = 512


@dataclass(frozen=True)
class SpanUnit:
    source_id: str
    section_id: str
    start_line: int
    end_line: int
    start_offset: int | None
    end_offset: int | None
    text: str
    lines: tuple[Record, ...]

    def contains(self, start, end, start_offset=None, end_offset=None):
        if not self.start_line <= start <= end <= self.end_line:
            return False
        if start_offset is None and end_offset is None:
            return self.start_offset is None
        if start != end or start_offset is None or end_offset is None:
            return False
        base = self.start_offset or 0
        return (
            base
            <= start_offset
            < end_offset
            <= base + len(self.lines[start - self.start_line]["text"])
        )

    def interval(self):
        return SourceInterval(
            self.source_id, self.start_line, self.end_line, self.start_offset, self.end_offset
        )

    def wire(self):
        return dict(
            source_id=self.source_id,
            section_id=self.section_id,
            start_line=self.start_line,
            end_line=self.end_line,
            start_offset=self.start_offset,
            end_offset=self.end_offset,
            text=self.text,
        )


def subdivide_spans(spans: Sequence[SpanUnit]) -> tuple[list[SpanUnit], list[SpanUnit]] | None:
    owned = [s.interval() for s in spans]
    if halves := bisect_items(spans):
        left, right = map(list, halves)
    elif spans:
        span = spans[0]

        def child(side, rows):
            return [
                replace(
                    span,
                    source_id=f"{span.source_id}.{side}",
                    lines=tuple(rows),
                    start_line=rows[0]["line_no"],
                    end_line=rows[-1]["line_no"],
                    start_offset=rows[0].get("start_offset"),
                    end_offset=rows[-1].get("end_offset"),
                    text="\n".join(row["text"] for row in rows),
                )
            ]

        if ranges := bisect_line_range(span.start_line, span.end_line):
            cut = ranges[1][0] - span.start_line
            left, right = child("L", span.lines[:cut]), child("R", span.lines[cut:])
        else:
            base = span.start_offset or 0
            offsets = bisect_codepoint_range(base, base + len(span.text))
            if not offsets:
                return None
            if span.start_offset is None and span.end_offset is None:
                # Check the actual endpoint without changing the frozen source interval.
                owned[0] = replace(owned[0], start_offset=0, end_offset=len(span.text))
            left, right = (
                child(
                    side,
                    [
                        dict(
                            span.lines[0],
                            start_offset=a,
                            end_offset=b,
                            text=span.text[a - base : b - base],
                        )
                    ],
                )
                for side, (a, b) in zip("LR", offsets, strict=True)
            )
    else:
        return None
    verify_subdivision_disjoint(owned, [s.interval() for s in left], [s.interval() for s in right])
    return left, right


def _groups(lines):
    rows = []
    size = 0
    for row in lines:
        length = len(row["text"].encode())
        if rows and (
            rows[0]["section_id"] != row["section_id"] or size + 1 + length > TARGET_SPAN_BYTES
        ):
            yield rows
            rows = []
            size = 0
        size += length + bool(rows)
        rows.append(row)
    if rows:
        yield rows


def group_spans(piece: Piece, number: int) -> list[SpanUnit]:
    spans = []
    for rows in _groups(piece.lines):
        text = "\n".join(r["text"] for r in rows)
        if text.strip():
            first, last = rows[0], rows[-1]
            spans.append(
                SpanUnit(
                    f"p{number}_s{len(spans) + 1}",
                    first["section_id"],
                    first["line_no"],
                    last["line_no"],
                    first.get("start_offset"),
                    last.get("end_offset"),
                    text,
                    tuple(rows),
                )
            )
    return spans


def source_payload(piece, spans, *, evidence=None):
    index = evidence or EvidenceIndex(spans)
    return dict(
        sources=[index.payload(s.source_id) for s in spans],
        context=[[r["line_no"], r["text"]] for r in piece.context],
    )


def _neighbors(lines, row, direction):
    index = row["line_no"] - 1
    offset = row.get("start_offset" if direction < 0 else "end_offset")
    if offset is None:
        index += direction
    remaining = CONTEXT_BYTES_PER_SIDE
    refs = []
    while 0 <= index < len(lines) and remaining > 0:
        text = lines[index]["text"]
        if direction < 0:
            end = len(text) if offset is None else offset
            part = text[max(0, end - remaining) : end].encode()[-remaining:].decode(errors="ignore")
            start = end - len(part)
        else:
            start = offset or 0
            part = text[start : start + remaining].encode()[:remaining].decode(errors="ignore")
            end = start + len(part)
        if part or not text:
            full = start == 0 and end == len(text)
            refs.append(
                dict(
                    line_no=index + 1,
                    start_offset=None if full else start,
                    end_offset=None if full else end,
                    text=part,
                )
            )
            remaining -= len(part.encode()) + 1
        if (direction < 0 and start) or (direction > 0 and end < len(text)):
            break
        index += direction
        offset = None
    return refs[::-1] if direction < 0 else refs


def partition(lines, sections, limit, preflight):
    valid = (
        {
            s.get("section_id")
            for s in sections
            if isinstance(s, dict) and isinstance(s.get("section_id"), str)
        }
        if isinstance(sections, list)
        else set()
    )
    if (
        not lines
        or not isinstance(lines, list)
        or not valid
        or len(valid) != len(sections)
        or any(
            not isinstance(r, dict)
            or type(r.get("line_no")) is not int
            or r["line_no"] != n
            or not isinstance(r.get("text"), str)
            or not isinstance(r.get("section_id"), str)
            or not r["section_id"]
            or r["section_id"] not in valid
            for n, r in enumerate(lines, 1)
        )
    ):
        raise DualModelCallError(
            stage="plan", code="SOURCE_INCOMPLETE", message="原文行号或章节不完整"
        )
    pieces = []

    def make(rows):
        return Piece(rows, _neighbors(lines, rows[0], -1) + _neighbors(lines, rows[-1], 1))

    def check(piece):
        spans = group_spans(piece, len(pieces) + 1)
        if (
            len(spans) > MAX_PIECE_SPANS
            or sum(len(r["text"].encode()) + 1 for r in piece.lines) - 1 > limit
        ):
            raise DualModelCallError(
                stage="plan", code="MODEL_WINDOW_EXCEEDED", message="超过分片上限"
            )
        if not spans:
            return
        try:
            preflight(piece, spans)
        except DualModelCallError as exc:
            if not piece.context or exc.code != "MODEL_WINDOW_EXCEEDED":
                raise
            piece.context.clear()
            preflight(piece, spans)

    def append(piece):
        check(piece)
        pieces.append(piece)

    groups = list(_groups(lines))
    cursor = 0
    while cursor < len(groups):

        def whole(count, cursor=cursor):
            return make([r for group in groups[cursor : cursor + count] for r in group])

        count = _largest_fit(min(MAX_PIECE_SPANS, len(groups) - cursor), whole, check)
        if count:
            append(whole(count))
            cursor += count
            continue
        rows = groups[cursor]

        def partial(count, rows=rows):
            return make(rows[:count])

        count = _largest_fit(len(rows), partial, check)
        if count:
            append(partial(count))
        else:
            row = rows[0]
            text = row["text"]
            offset = 0
            if not text:
                check(partial(1))
            while offset < len(text):

                def fragment(size, row=row, text=text, offset=offset):
                    return make(
                        [
                            dict(
                                row,
                                text=text[offset : offset + size],
                                start_offset=offset,
                                end_offset=offset + size,
                            )
                        ]
                    )

                size = _largest_fit(min(len(text) - offset, limit), fragment, check)
                if not size:
                    check(fragment(1))
                append(fragment(size))
                offset += size
            count = 1
        if count < len(rows):
            groups[cursor] = rows[count:]
        else:
            cursor += 1
    return pieces
