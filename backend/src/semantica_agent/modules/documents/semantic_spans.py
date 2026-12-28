from bisect import bisect_left, bisect_right
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from itertools import chain, groupby, pairwise
from operator import attrgetter, itemgetter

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
from .structural_index import SqlBlockRegion, StructuralIndex, TableRegion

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


def intersecting_regions(index: StructuralIndex, start: int, end: int) -> StructuralIndex:
    """The parser emits ordered, non-overlapping regions of each kind."""
    tables, blocks = index.tables, index.sql_blocks
    return StructuralIndex(
        tables[
            bisect_left(tables, start, key=attrgetter("end_line")) : bisect_right(
                tables, end, key=attrgetter("start_line")
            )
        ],
        blocks[
            bisect_left(blocks, start, key=attrgetter("fence_end_line")) : bisect_right(
                blocks, end, key=attrgetter("fence_start_line")
            )
        ],
    )


def owns_text(text, offset, line, index):
    # A whitespace-only slice or line inside a verbatim SQL literal still carries evidence.
    if text.strip():
        return True
    if index is None:
        return False
    local = intersecting_regions(index, line, line)
    if local.is_empty:
        return False
    return (
        offset is not None
        or bool(text)
        or any(
            begin <= line <= finish
            for block in local.sql_blocks
            for begin, finish in block.statement_ranges
        )
    )


def _runtime_cut(index, start, end, target):
    at_target = intersecting_regions(index, target, target)
    if at_target.is_empty:
        return target
    preferred = at_target.preferred_split_after(start, end, target)
    if preferred is not None:
        return preferred
    # Merge overlapping statements into disjoint chains in O(S) so clean cuts
    # around chains never straddle any statement.
    chains = []
    for block in at_target.sql_blocks:
        for begin, finish in block.statement_ranges:
            if chains and begin <= chains[-1][1]:
                chains[-1] = (chains[-1][0], max(chains[-1][1], finish))
            else:
                chains.append((begin, finish))
    cuts = (cut for cb, cf in chains for cut in (cb - 1, cf) if start <= cut < end)
    return min(cuts, key=lambda n: (abs(n - target), n), default=target)


def subdivide_spans(
    spans: Sequence[SpanUnit], structural_index: StructuralIndex | None = None
) -> tuple[list[SpanUnit], list[SpanUnit]] | None:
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
            if structural_index and not structural_index.is_empty:
                cut = (
                    _runtime_cut(structural_index, span.start_line, span.end_line, ranges[0][1])
                    - span.start_line
                    + 1
                )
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


@dataclass(frozen=True)
class _IndexedPiece(Piece):
    # Only the anchor and the source/context intervals enter checkpoints.
    structural_index: StructuralIndex = field(kw_only=True, repr=False, compare=False)
    original: Sequence[Record] = field(kw_only=True, repr=False, compare=False)
    context_dropped: bool = field(default=False, kw_only=True, compare=False)


def _structured_groups(lines, index, limit, *, unit_fits=None):
    # A parser soft anchor can start a new evidence section inside a table.
    for _, section in groupby(lines, key=itemgetter("section_id")):
        yield from _section_groups(list(section), index, limit, unit_fits=unit_fits)


def _section_groups(lines, index, limit, *, unit_fits=None):
    # Preserve baseline grouping everywhere unless a baseline cut actually breaks
    # a fitting or indivisible indexed table / SQL block.
    first, last = lines[0]["line_no"], lines[-1]["line_no"]
    local = intersecting_regions(index, first, last)
    regions = sorted(
        (max(first, s), min(last, e), s >= first and e <= last, r)
        for s, e, r in [
            *((t.start_line, t.end_line, t) for t in local.tables),
            *((b.fence_start_line, b.fence_end_line, b) for b in local.sql_blocks),
        ]
    )
    if not regions:
        yield from _groups(lines)
        return
    base = list(_groups(lines))
    cap = min(limit, TARGET_SPAN_BYTES)
    prefix = [0]
    for row in lines:
        prefix.append(prefix[-1] + len(row["text"].encode()) + 1)

    sql_chains_by_region = {}
    for _, _, _, region in regions:
        if isinstance(region, SqlBlockRegion):
            chains = []
            for begin, finish in region.statement_ranges:
                if chains and begin <= chains[-1][1]:
                    chains[-1] = (chains[-1][0], max(chains[-1][1], finish))
                else:
                    chains.append((begin, finish))
            sql_chains_by_region[id(region)] = (chains, [b for b, _ in chains])

    def _fits(u_start, u_end):
        if (prefix[u_end - first + 1] - prefix[u_start - first] - 1) > cap:
            return False
        return unit_fits is None or unit_fits(u_start, u_end)

    def _breaks(cut, lo, hi, complete, region):
        if not (lo <= cut < hi):
            return False
        if isinstance(region, TableRegion):
            if complete and _fits(lo, hi):
                return True
            if cut < region.separator_line:
                return (
                    region.start_line >= first
                    and region.separator_line <= hi
                    and _fits(region.start_line, region.separator_line)
                )
            return (
                cut == region.separator_line
                and region.start_line >= first
                and region.separator_line + 1 <= hi
                and _fits(region.start_line, region.separator_line + 1)
            )
        chains, starts = sql_chains_by_region[id(region)]
        if not chains:
            return False
        idx = bisect_right(starts, cut) - 1
        if idx < 0:
            return False
        cb, cf = chains[idx]
        return lo <= cb <= cut < cf <= hi and _fits(cb, cf)

    i = 0
    r_idx = 0
    n_regions = len(regions)
    while i < len(base):
        j = i
        sliced_indices = []
        while j + 1 < len(base):
            cut = base[j][-1]["line_no"]
            while r_idx < n_regions and regions[r_idx][1] <= cut:
                r_idx += 1
            hit = False
            k = r_idx
            while k < n_regions and regions[k][0] <= cut:
                if _breaks(cut, *regions[k]):
                    hit = True
                    if not sliced_indices or sliced_indices[-1] != k:
                        sliced_indices.append(k)
                k += 1
            if hit:
                j += 1
            else:
                break
        if j == i:
            yield base[i]
            i += 1
            continue
        merged = [row for g in base[i : j + 1] for row in g]
        m_first, m_last = merged[0]["line_no"], merged[-1]["line_no"]
        sliced = [
            (max(m_first, regions[idx][0]), min(m_last, regions[idx][1]), regions[idx][3])
            for idx in sliced_indices
        ]
        cursor = 0
        for lo, hi, region in sliced:
            if lo - m_first > cursor:
                yield from _groups(merged[cursor : lo - m_first])
            cursor = hi - m_first + 1
            rows = merged[lo - m_first : cursor]
            if sum(len(r["text"].encode()) + 1 for r in rows) - 1 <= limit:
                yield rows
                continue
            if isinstance(region, TableRegion):
                cuts = range(max(lo, region.separator_line + 1), hi)
            else:
                cuts = (
                    a
                    for (_, a), (b, _) in pairwise(region.statement_ranges)
                    if lo <= a < b and a < hi
                )
            group = []
            size = 0
            pos = 0
            for cut in chain(cuts, (hi,)):
                atom = rows[pos : cut - lo + 1]
                pos += len(atom)
                length = sum(len(r["text"].encode()) + 1 for r in atom)
                if group and size + length - 1 > TARGET_SPAN_BYTES:
                    yield group
                    group, size = [], 0
                group.extend(atom)
                size += length
            yield group
        if cursor < len(merged):
            yield from _groups(merged[cursor:])
        i = j + 1


def _groups(
    lines,
    structural_index: StructuralIndex | None = None,
    *,
    limit=TARGET_SPAN_BYTES,
    unit_fits=None,
):
    if lines and structural_index and not structural_index.is_empty:
        yield from _structured_groups(lines, structural_index, limit, unit_fits=unit_fits)
        return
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


def group_spans(
    piece: Piece, number: int, structural_index: StructuralIndex | None = None
) -> list[SpanUnit]:
    spans = []
    if structural_index is None and isinstance(piece, _IndexedPiece):
        structural_index = piece.structural_index
    for rows in _groups(piece.lines, structural_index):
        text = "\n".join(r["text"] for r in rows)
        first, last = rows[0], rows[-1]
        if owns_text(text, first.get("start_offset"), first["line_no"], structural_index):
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


def _context(neighbors, original, index, start, end):
    local = intersecting_regions(index, start, start)
    if local.is_empty:
        return neighbors
    numbers = local.readonly_context_lines(start, end)
    pair = ()
    if local.tables and start > local.tables[0].header_line:
        table = local.tables[0]
        pair = (table.header_line, table.separator_line)
    remaining = CONTEXT_BYTES_PER_SIDE
    refs = {}
    # The pair is read-only only after both lines have left the owned interval.
    batches = [(n,) for n in reversed(numbers) if n not in pair]
    if pair and start > pair[-1]:
        batches.insert(0, pair)
    for batch in batches:
        positions = [n - original[0]["line_no"] for n in batch]
        if not all(0 <= i < len(original) for i in positions):
            continue
        if sum(len(original[i]["text"]) + 1 for i in positions) > remaining:
            continue
        size = sum(len(original[i]["text"].encode()) + 1 for i in positions)
        if size > remaining:
            continue
        remaining -= size
        for n, i in zip(batch, positions, strict=True):
            refs[n, None, None] = dict(
                line_no=n, text=original[i]["text"], start_offset=None, end_offset=None
            )
    for row in neighbors:
        n = row["line_no"]
        if n not in pair and (n, None, None) not in refs:
            refs.setdefault((n, row.get("start_offset"), row.get("end_offset")), row)
    return sorted(refs.values(), key=lambda r: (r["line_no"], r.get("start_offset") or 0))


def source_payload(piece, spans, *, evidence=None, structural_index: StructuralIndex | None = None):
    context = piece.context
    if isinstance(piece, _IndexedPiece):
        if piece.context_dropped:
            structural_index = None
        elif structural_index is None:
            structural_index = piece.structural_index
    if structural_index and not structural_index.is_empty and spans and piece.lines:
        start, end = spans[0].start_line, spans[-1].end_line
        if start > piece.lines[0]["line_no"]:
            original = piece.lines
            if isinstance(piece, _IndexedPiece):
                # Replace the parent's hints instead of accumulating contexts.
                original = piece.original
                context = _neighbors(original, piece.lines[0], -1) + _neighbors(
                    original, piece.lines[-1], 1
                )
            context = _context(context, original, structural_index, start, end)
    index = evidence or EvidenceIndex(spans)
    return dict(
        sources=[index.payload(s.source_id) for s in spans],
        context=[[r["line_no"], r["text"]] for r in context],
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


def partition(lines, sections, limit, preflight, structural_index: StructuralIndex | None = None):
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
        neighbors = _neighbors(lines, rows[0], -1) + _neighbors(lines, rows[-1], 1)
        if structural_index and not structural_index.is_empty:
            context = _context(
                neighbors, lines, structural_index, rows[0]["line_no"], rows[-1]["line_no"]
            )
            return _IndexedPiece(rows, context, structural_index=structural_index, original=lines)
        return Piece(rows, neighbors)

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
            if isinstance(piece, _IndexedPiece):
                return replace(piece, context_dropped=True)

    def append(piece):
        pieces.append(check(piece) or piece)

    raw_prefix = [0]
    for r in lines:
        raw_prefix.append(raw_prefix[-1] + len(r["text"].encode()) + 1)
    unit_fit_cache = {}

    def _can_fit_unit(u_start, u_end, cap):
        if u_start < 1 or u_end > len(lines) or u_start > u_end:
            return False
        if (raw_prefix[u_end] - raw_prefix[u_start - 1] - 1) > cap:
            return False
        key = (u_start, u_end)
        if key not in unit_fit_cache:
            try:
                check(make(lines[u_start - 1 : u_end]))
                unit_fit_cache[key] = True
            except DualModelCallError as exc:
                if exc.code != "MODEL_WINDOW_EXCEEDED":
                    raise
                unit_fit_cache[key] = False
        return unit_fit_cache[key]

    group_cap = min(limit, TARGET_SPAN_BYTES)
    groups = list(
        _groups(
            lines,
            structural_index,
            limit=limit,
            unit_fits=(lambda s, e: _can_fit_unit(s, e, group_cap))
            if structural_index and not structural_index.is_empty
            else None,
        )
    )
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
        if structural_index and not structural_index.is_empty and 0 < count < len(rows):
            start = rows[0]["line_no"]
            end = rows[-1]["line_no"]
            local = intersecting_regions(structural_index, start, end)

            sql_chains = []
            for block in local.sql_blocks:
                for begin, finish in block.statement_ranges:
                    if sql_chains and begin <= sql_chains[-1][1]:
                        sql_chains[-1] = (sql_chains[-1][0], max(sql_chains[-1][1], finish))
                    else:
                        sql_chains.append((begin, finish))
            chain_starts = [b for b, _ in sql_chains]

            def _unit_fits(u_start, u_end, *, start=start, end=end):
                return start <= u_start <= u_end <= end and _can_fit_unit(u_start, u_end, limit)

            def _adjust(
                limit_count,
                *,
                start=start,
                end=end,
                local=local,
                sql_chains=sql_chains,
                chain_starts=chain_starts,
                unit_fits=_unit_fits,
            ):
                c = limit_count
                target = start + c - 1
                at_target = intersecting_regions(local, target, target)
                needs_pref = any(
                    (
                        t.start_line <= target < t.separator_line
                        and unit_fits(t.start_line, t.separator_line)
                    )
                    or (
                        target == t.separator_line and unit_fits(t.start_line, t.separator_line + 1)
                    )
                    for t in at_target.tables
                )
                if not needs_pref and sql_chains:
                    idx = bisect_right(chain_starts, target) - 1
                    if idx >= 0:
                        cb, cf = sql_chains[idx]
                        if cb <= target < cf and unit_fits(cb, cf):
                            needs_pref = True
                if needs_pref:
                    preferred = at_target.preferred_split_after(start, end, target)
                    if preferred is not None and preferred <= target:
                        c = preferred - start + 1
                # Protect fitting (unclipped) tables, header/separator pairs (or header+first row),
                # and fitting disjoint SQL statement chains straddling the capacity cut.
                cut_line = start + c - 1
                adjusted = c
                for t in local.tables:
                    if start < t.start_line <= cut_line < t.end_line:
                        fits_full = unit_fits(t.start_line, t.end_line)
                        fits_head = (
                            cut_line < t.separator_line
                            and unit_fits(t.start_line, t.separator_line)
                        ) or (
                            cut_line == t.separator_line
                            and unit_fits(t.start_line, t.separator_line + 1)
                        )
                        if fits_full or fits_head:
                            adjusted = min(adjusted, t.start_line - start)
                if sql_chains:
                    idx = bisect_right(chain_starts, cut_line) - 1
                    if idx >= 0:
                        cb, cf = sql_chains[idx]
                        if start < cb <= cut_line < cf and unit_fits(cb, cf):
                            adjusted = min(adjusted, cb - start)
                return adjusted if adjusted > 0 else c

            orig_count = count
            cand = _adjust(orig_count)
            while cand != orig_count and cand > 0:
                try:
                    check(partial(cand))
                    count = cand
                    break
                except DualModelCallError as exc:
                    if exc.code != "MODEL_WINDOW_EXCEEDED":
                        raise
                    smaller = _largest_fit(cand - 1, partial, check)
                    if not smaller:
                        count = orig_count
                        break
                    next_cand = _adjust(smaller)
                    if next_cand == smaller:
                        count = smaller
                        break
                    cand = next_cand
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
