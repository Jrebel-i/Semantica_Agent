"""Deterministic physical source windows shared by generation and verification."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from typing import Any

from semantica_agent.request_budget import BudgetError, ModelBudget

from . import legacy_review, notices, references, review
from .migrator import (
    ANCHOR_RULE,
    COMPACT_RULE,
    F8A4D1E_SOURCE_RULE,
    SOURCE_RULE,
    VERIFY_RULE,
    DualModelCallError,
    migration_prompts,
    serialize_request,
    valid_mention,
)
from .parser import _MD_TABLE_SEP_RE
from .review import EXAMPLES, GUIDANCE, direct_anchor, feedback, template_guidance
from .statements import (
    exploratory_filter_table_row,
    extract_observed_distribution_tokens,
    observed_distribution_tables,
    statement_key,
    table_header_for_row,
)

Record = dict[str, Any]
PLAN_VERSION = "physical-v1"
REVIEW_PROTOCOL = "physical-scope-v1"
PREFLIGHT_BOUNDED_VERIFY = "bounded-verify-v1"
PREFLIGHT_VERIFY_RESERVE_CAP = 24_576
EMPTY = {"candidates": [], "mentions": [], "pending_verification_items": []}


@dataclass(frozen=True)
class Model:
    name: str
    budget: ModelBudget
    policy: review.GuidancePolicy = "wave4"
    template_index: dict[str, set[int]] | None = dataclass_field(
        default=None, compare=False, repr=False
    )

    def check(self, stage: str, data: Record, reserve: int = 0) -> bytes:
        request = serialize_request(stage, self.name, self.budget, **data)
        try:
            self.budget.check(request + b" " * reserve)
            return request
        except BudgetError as exc:
            raise DualModelCallError(
                stage=stage, code="MODEL_WINDOW_EXCEEDED", message=str(exc)
            ) from exc


@dataclass(frozen=True)
class Piece:
    lines: list[Record]
    context: list[Record]
    guidance: str = ""

    def anchor(self) -> Record:
        first, last = self.lines[0], self.lines[-1]
        return dict(
            start_line=first["line_no"],
            end_line=last["line_no"],
            start_offset=first.get("start_offset"),
            end_offset=last.get("end_offset"),
            page_number=first.get("page_number"),
            paragraph_index=first.get("paragraph_index"),
            context=[{k: v for k, v in row.items() if k != "text"} for row in self.context],
        )

    def payload(self, source: Record) -> Record:
        result = dict(**source, lines=self.lines, context=self.context)
        if self.guidance:
            base = result.get("review_guidance", {})
            result["review_guidance"] = {
                stage: (base.get(stage, "") if isinstance(base, dict) else base) + self.guidance
                for stage in ("generate", "verify")
            }
        if source.get("review_protocol") == REVIEW_PROTOCOL:
            anchor = self.anchor()
            result["review_range"] = {
                k: anchor[k] for k in ("start_line", "end_line", "start_offset", "end_offset")
            }
        if "formula_context" in source:
            result.pop("formula_context")
            for fact in source["formula_context"]:
                if any(
                    row["line_no"] == fact["shorthand_line"] and row.get("start_offset") is None
                    for row in self.lines
                ):
                    result["formula_context"] = [fact]
                    result["review_guidance"] = {
                        stage: text + review.FORMULA_RULE
                        for stage, text in result["review_guidance"].items()
                    }
        if "reference_checks" in source or "review_notices" in source:
            whole = {r["line_no"] for r in self.lines if r.get("start_offset") is None}
            result["reference_checks"] = [
                f for f in source.get("reference_checks", []) if references.in_lines(f, whole)
            ]
            if source.get("review_protocol") == REVIEW_PROTOCOL:
                hints = references.schema_context(
                    self.lines, source.get("reference_checks", []), whole
                )
                if hints:
                    result["schema_context"] = hints
                    result["review_guidance"] = {
                        stage: text + review.SCHEMA_RULE
                        for stage, text in result.get("review_guidance", {}).items()
                    }
            if "linked_excerpts" in source:
                result["linked_excerpts"] = [
                    r for r in source["linked_excerpts"] if r["line"] in whole
                ]
            if "review_notices" in source:
                result["review_notices"] = [
                    n for n in source["review_notices"] if n["start_line"] in whole
                ]
        return result


def plan_digest(
    source: Record,
    parser: str,
    digest: str,
    endpoint: str,
    models: list[Model],
    pieces: list[Piece],
    *,
    frozen_digest: str | None = None,
) -> str:
    original = source.copy()
    legacy = original.pop("legacy_classify", False)
    identity = [
        PLAN_VERSION,
        {
            stage: migration_prompts(model.budget, legacy)[stage]
            for stage, model in zip(("generate", "verify"), models, strict=True)
        },
        original,
        parser,
        digest,
        endpoint,
    ]
    requests = []
    # Preserve existing digests. For new options bind the exact effective instructions
    # and request flags, including the stage-specific base prompt.
    if (
        source.get("anchor_rule") in (SOURCE_RULE, F8A4D1E_SOURCE_RULE)
        or "disable_thinking_models" in source
        or "max_batch_bytes" in source
    ):
        for stage, model in zip(("generate", "verify"), models, strict=True):
            requests.append(serialize_request(stage, model.name, model.budget, **source).decode())

    if frozen_digest:
        # Only the budget element of the JSON array varies across older layouts.
        # Reuse the request bytes and the exact default separator.
        prefix = hashlib.sha256(json.dumps(identity, sort_keys=True)[:-1].encode() + b", ")
        suffix = b", " + json.dumps(requests, sort_keys=True)[1:].encode() if requests else b"]"

    def hasher(*, exclude_none, record_flag):
        excluded = {
            "target_input",
            "synthesis_output",
            "synthesis_response_bytes",
            "synthesis_reduce_bytes",
            "structured_output_mode",
        }
        if not record_flag:
            excluded.add("omit_temperature")
        budgets = [
            (m.name, m.budget.model_dump(exclude=excluded, exclude_none=exclude_none))
            for m in models
        ]
        if frozen_digest:
            state = prefix.copy()
            state.update(json.dumps(budgets, sort_keys=True).encode() + suffix)
            return state
        return hashlib.sha256(json.dumps([*identity, budgets, *requests], sort_keys=True).encode())

    # Before Wave E the default temperature was implicit. Wave E also wrote
    # explicit false values. Replay both layouts only on a full digest match.
    enabled = any(model.budget.omit_temperature for model in models)
    flags = (False, True) if frozen_digest and not enabled else (enabled,)
    states = [
        hasher(exclude_none=skip_nulls, record_flag=record_flag)
        for record_flag in flags
        for skip_nulls in ((True, False) if frozen_digest else (True,))
    ]
    # Include per-piece guidance and physical scope without changing old checkpoints.
    profile = (
        original
        if original.get("review_protocol") == REVIEW_PROTOCOL or models[0].policy == "wave5"
        else {}
    )
    for piece in pieces:
        payload = json.dumps(piece.payload(profile), sort_keys=True, ensure_ascii=False).encode()
        for state in states:
            state.update(payload)
    if frozen_digest and any(state.hexdigest() == frozen_digest for state in states[1:]):
        return frozen_digest
    return states[0].hexdigest()


def _context(
    lines: list[Record],
    headings: dict[int, int],
    start: int,
    breadcrumbs: list[Record],
    header: Record | None,
    offset: int,
) -> list[Record]:
    refs = {
        row["line_no"]: dict(row, kind="breadcrumb")
        for row in breadcrumbs
        if row["line_no"] <= start and headings[row["line_no"]] < headings.get(start + 1, 99)
    }
    if header and "|" in lines[start]["text"] and header["line_no"] <= start:
        refs[header["line_no"]] = dict(header, kind="table_header")
    if offset or start:
        prior = lines[start if offset else start - 1]
        if not offset and not prior["text"].strip():
            prior = next(
                (lines[i] for i in range(start - 2, -1, -1) if lines[i]["text"].strip()), prior
            )
        end = offset or len(prior["text"])
        begin = max(0, end - 128)
        if end and prior["line_no"] not in refs:
            refs[prior["line_no"]] = dict(
                prior,
                kind="premise",
                text=prior["text"][begin:end],
                start_offset=begin,
                end_offset=end,
            )
    return list(refs.values())


def _largest_fit(upper, make, check):
    """Bound work by the local window, even on multi-megabyte single lines."""
    lo, hi = 0, 1
    while hi <= upper:
        try:
            check(make(hi))
        except DualModelCallError:
            break
        lo, hi = hi, hi * 2
    hi = min(upper + 1, hi)
    while hi - lo > 1:
        mid = (hi + lo) // 2
        try:
            check(make(mid))
        except DualModelCallError:
            hi = mid
        else:
            lo = mid
    return lo


def plan(
    source: Record, lines: list[Record], sections: list[Record], generate: Model, verify: Model
) -> list[Piece]:
    if (
        not lines
        or not isinstance(lines, list)
        or not isinstance(sections, list)
        or not sections
        or any(
            not isinstance(row, dict)
            or row.get("line_no") != n
            or not isinstance(row.get("text"), str)
            for n, row in enumerate(lines, 1)
        )
    ):
        raise DualModelCallError(
            stage="generate", code="SOURCE_INCOMPLETE", message="原文行号不完整"
        )

    def check(piece: Piece):
        # A large context can still yield a truncated list of claims. Bound numbered
        # source rows separately, then check both complete requests as usual.
        limit = source.get("max_batch_bytes")
        if limit and len(json.dumps(piece.lines, ensure_ascii=False).encode()) > limit:
            raise DualModelCallError(
                stage="generate", code="MODEL_WINDOW_EXCEEDED", message="原文超过单片字节上限"
            )
        payload = piece.payload(source)
        generate.check("generate", payload)
        # Leave room for candidate JSON. Check the actual serialized output again
        # immediately before verification, including JSON string escaping.
        verify_reserve = min(generate.budget.output, verify.budget.window // 4)
        if source.get("preflight_policy") == PREFLIGHT_BOUNDED_VERIFY:
            verify_reserve = min(verify_reserve, PREFLIGHT_VERIFY_RESERVE_CAP)
        verify.check(
            "verify",
            dict(**payload, generated_payload=EMPTY),
            verify_reserve,
        )

    headings = {s["start_line"]: s["level"] for s in sections if s["title"] != "正文"}
    breadcrumbs = []
    header = None
    pieces = []
    start = 0
    while start < len(lines):
        if source.get("table_policy") and start and _MD_TABLE_SEP_RE.match(lines[start]["text"]):
            header = lines[start - 1] if "|" in lines[start - 1]["text"] else None
        context = _context(lines, headings, start, breadcrumbs, header, 0)

        def whole(count, start=start, context=context):
            rows = lines[start : start + count]
            hints = ""
            if generate.template_index is not None:
                whole = {
                    row["line_no"]
                    for row in rows
                    if row.get("start_offset") is None and row.get("end_offset") is None
                }
                hints = review.render_template_guidance(
                    generate.template_index, whole_line_numbers=whole
                )
            return Piece(rows, context, hints)

        # Without formula or schema hints, extending whole rows only adds
        # content. Bound the probe by a lower limit on the serialized size.
        if (
            not start
            and len(lines) > 1
            and not (
                source.get("max_batch_bytes")
                or source.get("reference_checks")
                or source.get("formula_context")
            )
            and all(row.get("end_offset") is None for row in lines)
            and sum(len(row["text"]) + len('{"line_no":1,"text":""}') for row in lines)
            <= min(generate.budget.window, verify.budget.window)
        ):
            candidate = whole(len(lines))
            try:
                check(candidate)
            except DualModelCallError:
                pass
            else:
                return [candidate]
        count = _largest_fit(len(lines) - start, whole, check)
        if count:
            end = start + count
            if end < len(lines):
                # Prefer section and paragraph boundaries, then complete table rows.
                cuts = range(end, start, -1)
                section = next((n for n in cuts if n + 1 in headings), None)
                paragraph = next((n for n in cuts if not lines[n - 1]["text"].strip()), None)
                end = section or paragraph or end
                if source.get("table_policy") == "group-v1":
                    for i in (end - 2, end - 1):
                        if (
                            start < i < len(lines) - 2
                            and "|" in lines[i]["text"]
                            and _MD_TABLE_SEP_RE.match(lines[i + 1]["text"])
                            and "|" in lines[i + 2]["text"]
                        ):
                            end = i
                            break
            pieces.append(whole(end - start))
        else:
            line = lines[start]
            offset = 0
            text = line["text"]
            if not text:
                check(whole(1))
            while offset < len(text):
                context = _context(lines, headings, start, breadcrumbs, header, offset)

                def fragment(size, line=line, offset=offset, text=text, context=context):
                    return Piece(
                        [
                            dict(
                                line,
                                text=text[offset : offset + size],
                                start_offset=offset,
                                end_offset=offset + size,
                            )
                        ],
                        context,
                    )

                size = _largest_fit(len(text) - offset, fragment, check)
                if not size:
                    check(fragment(1))
                pieces.append(fragment(size))
                offset += size
            end = start + 1
        for idx in range(start, end):
            row = lines[idx]
            if idx + 1 in headings:
                while breadcrumbs and headings[breadcrumbs[-1]["line_no"]] >= headings[idx + 1]:
                    breadcrumbs.pop()
                breadcrumbs.append(row)
            if "|" not in row["text"]:
                header = None
            elif idx and _MD_TABLE_SEP_RE.match(row["text"]) and "|" in lines[idx - 1]["text"]:
                header = lines[idx - 1]
        start = end
    return pieces


# A local verifier cannot authorize a non-local exception. Keep the linked
# evidence for review instead of silently promoting a contradictory rule.
_EXCEPTION = re.compile(
    r"不(?:含|包|适用|计|得|再|应|能|可|是|等于|纳入|成立)|非(?:此|本|以上)|禁止|不得|除外|例外|排除|除非|另有|但|否定|豁免|除.{1,64}以外|"
    r"\b(?:not|except|unless|excluding|never|however)\b",
    re.I,
)


_CONTINUATION = re.compile(r"^(?:[=+×÷]|但|除非|除外|例外|否则|however\b|except\b|unless\b)", re.I)
_GOVERNING = re.compile(
    r"全部|所有|全体|全表|通用|全局|统一|默认|以下|下文|上述|以上|本文|本节|"
    r"\b(?:all|global|every|following|above|below|default)\b",
    re.I,
)


def _exceptions(text):
    # Different exclusions must not certify each other.
    signals = set()
    for clause in re.split(r"[，,。；;：:\n]", text):
        if match := _EXCEPTION.search(clause):
            signals.add(clause[match.start() :].strip().casefold())
    return signals


_DISTRIBUTION_HEADING = re.compile(r"##\s*筛选值分布\(多值组合\s*=\s*口径不固定,编排器需验证\)\s*")


def _ignored_boundary_lines(piece: Piece) -> set[int]:
    ignored = set()
    first = piece.lines[0]["line_no"]
    for table in observed_distribution_tables(piece.lines):
        span = "\n".join(
            row["text"]
            for row in piece.lines[table["start_line"] - first : table["end_line"] - first + 1]
        )
        if not extract_observed_distribution_tokens(span)[0]:
            continue
        ignored.update(range(table["start_line"], table["end_line"] + 1))
        index = table["start_line"] - first - 1
        while index >= 0 and not piece.lines[index]["text"].strip():
            index -= 1
        if index >= 0:
            row = piece.lines[index]
            if _DISTRIBUTION_HEADING.fullmatch(unicodedata.normalize("NFKC", row["text"])):
                ignored.add(row["line_no"])
    return ignored


def _boundary_text(piece: Piece, ignored: set[int], *, tail: bool) -> list[str]:
    rows = reversed(piece.lines) if tail else iter(piece.lines)
    texts = []
    for row in rows:
        text = row["text"].strip()
        if not text or row["line_no"] in ignored:
            continue
        if "|" in text and _EXCEPTION.search(text):
            local_line = row["line_no"] - piece.lines[0]["line_no"] + 1
            header = table_header_for_row(piece.lines, local_line)
            if exploratory_filter_table_row(row["text"], header) is not None:
                continue
        texts.append(text)
        if len(texts) == 2:
            break
    return texts[::-1] if tail else texts


def _window_claims(window, codes, ignored):
    piece, generated, verified = window
    claims: dict[str, set[str]] = {}
    confirmed: dict[str, set[str]] = {}
    covered_lines: set[int] = set()
    if not generated.get("mentions") and any(row["text"].strip() for row in piece.lines):
        codes["BOUNDARY_UNCONFIRMED"] = "非空分片缺少提及及跳过分类，无法排除遗漏"
    first = piece.lines[0]["line_no"]
    for response, field in (
        (generated, "candidates"),
        (generated, "mentions"),
        (verified, "verified_mentions"),
    ):
        items = response.get(field)
        if not isinstance(items, list):
            codes["BOUNDARY_UNCONFIRMED"] = "相邻分片缺少候选或核验结果"
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            term = item.get("term" if field == "candidates" else "normalized_term")
            claim = item.get("summary" if field == "candidates" else "summary_claim")
            if not all(isinstance(v, str) and v.strip() for v in (term, claim)):
                codes["BOUNDARY_UNCONFIRMED"] = "相邻分片的陈述不完整"
                continue
            term = term.strip().casefold()
            signals = _exceptions(claim)
            claims.setdefault(term, set()).update(signals)
            if field == "verified_mentions":
                confirmed.setdefault(term, set()).update(signals)
            anchor = direct_anchor(item)
            start, end = anchor.get("start_line"), anchor.get("end_line")
            if type(start) is int and type(end) is int and first <= start <= end:
                for row in piece.lines[start - first : end - first + 1]:
                    if row["line_no"] not in ignored:
                        claims[term].update(_exceptions(row["text"]))
                    if field == "verified_mentions":
                        covered_lines.add(row["line_no"])
    return claims, confirmed, covered_lines


def _boundary_issues(
    left: tuple[Piece, Record, Record], right: tuple[Piece, Record, Record]
) -> dict[str, str]:
    """Check non-local restrictions. combine checks occurrence coverage within each piece."""
    codes = {}
    previous, current = left[0], right[0]
    if right[2].get("boundary_status") != "ok":
        codes["BOUNDARY_UNCONFIRMED"] = "核验未确认相邻分片的条件、重复和遗漏"
    ignored_left = _ignored_boundary_lines(previous)
    ignored_right = _ignored_boundary_lines(current)
    tail = _boundary_text(previous, ignored_left, tail=True)
    head = _boundary_text(current, ignored_right, tail=False)
    if (
        any(_EXCEPTION.search(line) for line in tail + head)
        or (tail and head and _EXCEPTION.search(tail[-1] + head[0]))
        or (head and _CONTINUATION.match(head[0]))
    ):
        codes["CROSS_BATCH_EXCEPTION"] = "需结合相邻分片核对否定、公式或例外"

    before, checked_left, covered_left = _window_claims(left, codes, ignored_left)
    after, checked_right, covered_right = _window_claims(right, codes, ignored_right)
    windows = (
        (previous, ignored_left, covered_left, before),
        (current, ignored_right, covered_right, after),
    )
    if "BOUNDARY_UNCONFIRMED" in codes and (
        any(before.values())
        or any(after.values())
        or any(
            _EXCEPTION.search(row.get("text", ""))
            for piece, ignored, _, _ in windows
            for row in (*piece.lines, *piece.context)
            if row.get("line_no") not in ignored
        )
    ):
        codes["CROSS_BATCH_EXCEPTION"] = "相邻分片的陈述含否定或例外，需复核"
    # Broadly scoped or unanchored exception lines anywhere in either window can govern
    # statements in the neighboring window even without sharing an extracted term.
    all_confirmed_left = set().union(*checked_left.values()) if checked_left else set()
    all_confirmed_right = set().union(*checked_right.values()) if checked_right else set()
    for piece, ignored, covered, _ in windows:
        for row in piece.lines:
            if row["line_no"] in ignored:
                continue
            signals = _exceptions(row["text"])
            if not signals:
                continue
            if row["line_no"] not in covered:
                codes["CROSS_BATCH_EXCEPTION"] = "相邻分片存在未锚定的否定或例外，需复核"
                break
            if _GOVERNING.search(row["text"]) and not signals <= (
                all_confirmed_left & all_confirmed_right
            ):
                codes["CROSS_BATCH_EXCEPTION"] = "相邻分片存在跨片适用的全局否定或例外，需复核"
                break
    shared = before.keys() & after.keys()
    # A governing exception can be on a separate line outside both mention anchors.
    if shared:
        for piece, ignored, _, claims in windows:
            for row in piece.lines:
                if row["line_no"] in ignored:
                    continue
                if signals := _exceptions(row["text"]):
                    text = row["text"].casefold()
                    for term in shared:
                        if term in text:
                            claims[term].update(signals)
    for term in shared:
        required = before[term] | after[term]
        if not required <= (checked_left.get(term, set()) & checked_right.get(term, set())):
            codes["CROSS_BATCH_EXCEPTION"] = "相邻分片未共同核实同一术语的否定或例外"
    return codes


def _covers_piece(piece: Piece, ranges: object) -> bool:
    """Check ordered physical spans. Only whole blank lines may be accounted for locally."""
    if not isinstance(ranges, list) or not ranges:
        return False
    lines = piece.lines
    first = lines[0]["line_no"]
    cursor = first
    for span in ranges:
        if not isinstance(span, dict) or span.keys() != {
            "start_line",
            "end_line",
            "start_offset",
            "end_offset",
        }:
            return False
        start, end = span["start_line"], span["end_line"]
        if (
            type(start) is not int
            or type(end) is not int
            or not cursor <= start <= end <= lines[-1]["line_no"]
        ):
            return False
        for key, row in (
            ("start_offset", lines[start - first]),
            ("end_offset", lines[end - first]),
        ):
            if type(span[key]) is not type(row.get(key)) or span[key] != row.get(key):
                return False
        if not _blank_gap(lines[cursor - first : start - first]):
            return False
        cursor = end + 1
    return _blank_gap(lines[cursor - first :])


def _blank_gap(lines: list[Record]) -> bool:
    return all(
        row.get("start_offset") is None
        and row.get("end_offset") is None
        and not row["text"].strip(" \t\r")
        for row in lines
    )


def _covers_candidates(piece: Piece, candidates, mentions: Counter) -> bool:
    identities = {key[:3] for key in mentions}
    spans = {(int(start), int(end)) for start, end, _ in identities}
    first = piece.lines[0]["line_no"]
    for start, end, term in candidates:
        if start == end:
            if (str(start), str(end), term) not in identities:
                return False
            continue
        required = {
            row["line_no"]
            for row in piece.lines[start - first : end - first + 1]
            if row["text"].strip() and not _MD_TABLE_SEP_RE.fullmatch(row["text"])
        }
        for left, right in spans:
            if start <= left <= right <= end:
                required.difference_update(range(left, right + 1))
        if required:
            return False
    return True


def combine(
    results: list[tuple[Piece, Record, Record]], facts=(), *, review_notices=(), policy="wave5"
) -> tuple[Record, Record, set[int]]:
    generated = {k: [] for k in EMPTY}
    verification = dict(
        status="ok", verification_diffs=[], verified_mentions=[], pending_verification_items=[]
    )
    warnings = set()
    wave5 = policy in ("wave5", "current")
    for number, (piece, gen, verified) in enumerate(results, 1):
        gen = references.reconcile(piece, gen, verified, facts)
        if wave5 and review_notices:
            whole = {
                row["line_no"]: row["section_id"]
                for row in piece.lines
                if row.get("start_offset") is None and row.get("end_offset") is None
            }
            local = [
                dict(note, section_id=whole[note["start_line"]])
                for note in review_notices
                if note.get("start_line") in whole
            ]
            gen, verified = gen.copy(), verified.copy()
            for receipt, key, text_field in (
                (gen, "pending_verification_items", "reason"),
                (verified, "pending_verification_items", "reason"),
                (verified, "verification_diffs", "message"),
            ):
                if isinstance(receipt.get(key), list):
                    receipt[key] = notices.remove_verbatim_notice_copies(
                        receipt[key], local, text_field=text_field
                    )
        codes = {}
        anchor = piece.anchor()
        first, last = anchor["start_line"], anchor["end_line"]
        if (
            verified.get("status") != "ok"
            or verified.get("verification_diffs")
            or (gen.get("pending_verification_items") or verified.get("pending_verification_items"))
        ):
            codes["BATCH_WARNING"] = "本片存在未决差异"
        if len(results) > 1:
            if not _covers_piece(piece, verified.get("covered_ranges")):
                codes["SOURCE_COVERAGE_MISMATCH"] = "核验范围缺失、重叠或未覆盖本片原文"
        if number > 1:
            codes.update(_boundary_issues(results[number - 2], results[number - 1]))
        candidates = set()
        coverage = []
        for target, raw in ((generated, gen), (verification, verified)):
            for key in target:
                if key == "status":
                    continue
                items = raw.get(key)
                if key == "verification_diffs" and isinstance(items, list):
                    items = [
                        {"message": i} if isinstance(i, str) and i.strip() else i for i in items
                    ]
                    if all(isinstance(i, dict) for i in items):
                        items = feedback(items)
                if (
                    raw.get("truncated")
                    or not isinstance(items, list)
                    or any(not isinstance(i, dict) for i in items)
                ):
                    codes["INCOMPLETE_RESPONSE"] = "模型响应不完整"
                    continue
                if key not in {"mentions", "verified_mentions", "candidates"}:
                    target[key].extend(items)
                    continue
                found = Counter()
                for item in items:
                    item = direct_anchor(item)
                    start, end = item.get("start_line"), item.get("end_line")
                    if (
                        type(start) is not int
                        or type(end) is not int
                        or not first <= start <= end <= last
                        or item.get("section_id") != piece.lines[start - first]["section_id"]
                    ):
                        codes["BATCH_ANCHOR_INVALID"] = "证据不在本片原文范围内"
                        continue
                    if any(
                        row["section_id"] != item["section_id"]
                        for row in piece.lines[start - first : end - first + 1]
                    ):
                        codes["ANCHOR_CROSSES_SECTION"] = "证据跨越原文章节"
                        continue
                    if key != "candidates" and not valid_mention(item):
                        codes["INVALID_MENTION"] = "提及缺少术语、陈述或有效分类"
                        continue
                    if any(
                        item.get(field) not in (None, anchor[field])
                        for field in ("start_offset", "end_offset")
                    ):
                        codes["DUPLICATE_EVIDENCE"] = "证据偏移越过本片范围或重复计入上下文"
                        continue
                    item = dict(item)
                    for field in ("start_offset", "end_offset"):
                        item.pop(field, None)
                        if anchor[field] is not None:
                            item[field] = anchor[field]
                    term = str(
                        item.get("term" if key == "candidates" else "normalized_term") or ""
                    ).strip()
                    if key == "candidates":
                        candidates.add((start, end, term))
                    summary = item.get("summary" if key == "candidates" else "summary_claim")
                    identity = statement_key(
                        dict(item, normalized_term=term, summary_claim=str(summary))
                    )
                    found[identity] += 1
                    if found[identity] > 1:
                        codes["DUPLICATE_EVIDENCE"] = "同一出处重复计入"
                        continue
                    target[key].append(item)
                if key != "candidates":
                    coverage.append(found)
        if (
            len(coverage) != 2
            or coverage[0] != coverage[1]
            or (len(results) > 1 and not _covers_candidates(piece, candidates, coverage[0]))
        ):
            codes["MENTION_COVERAGE_MISMATCH"] = "生成与核验的提及覆盖不一致"
        if codes:
            warnings.add(number)
        if wave5 and verified.get("status") == "warning":
            verification["status"] = "warning"
        elif verified.get("verification_diffs") and isinstance(
            verified["verification_diffs"], list
        ):
            codes.pop("BATCH_WARNING", None)
        for code, message in codes.items():
            verification["verification_diffs"].append(
                dict(
                    code=code,
                    diff_id=f"batch_{number}_{code}",
                    severity="warning",
                    section_id=piece.lines[0]["section_id"],
                    start_line=first,
                    end_line=last,
                    message=message,
                    batch_number=number,
                    previous_range=results[number - 2][0].anchor() if number > 1 else None,
                    current_range=anchor,
                    linked_line=results[number - 2][0].lines[-1]["line_no"] if number > 1 else None,
                )
            )
    return generated, verification, warnings


def plan_for_task(
    source,
    lines,
    sections,
    parser,
    content_hash,
    endpoint,
    models,
    frozen_digest,
    *,
    renew_verifier=False,
    navigation_context=False,
    disable_thinking_models=(),
    max_batch_bytes=None,
    historical_profile=False,
):
    """Only resume an exact historical plan. New tasks use compact output."""
    verifier = models[1].name
    verifier_only = verifier in disable_thinking_models and verifier != models[0].name
    disabled = sorted({model.name for model in models}.intersection(disable_thinking_models))
    navigation_rule = F8A4D1E_SOURCE_RULE if historical_profile else SOURCE_RULE
    current = dict(
        source,
        anchor_rule=navigation_rule if navigation_context else VERIFY_RULE,
        preflight_policy=PREFLIGHT_BOUNDED_VERIFY,
    )
    if max_batch_bytes:
        current["max_batch_bytes"] = max_batch_bytes
    if disabled:
        current["disable_thinking_models"] = disabled

    def evaluate(profile):
        pieces = plan(profile, lines, sections, *models)
        digest = plan_digest(
            profile, parser, content_hash, endpoint, models, pieces, frozen_digest=frozen_digest
        )
        return profile, pieces, digest

    if not frozen_digest:
        return evaluate(current)
    # Try the current wire first. It may no longer fit a historical window.
    failure = None
    try:
        preferred = evaluate(current)
        if preferred[2] == frozen_digest:
            return preferred
    except DualModelCallError as exc:
        failure = exc

    previous = dict(source)
    previous.pop("preflight_policy", None)
    bounded = dict(previous, preflight_policy=PREFLIGHT_BOUNDED_VERIFY)
    historical = []
    for profile in (previous, bounded):
        historical.append(profile)
        historical.extend(
            dict(profile, anchor_rule=rule) for rule in (ANCHOR_RULE, COMPACT_RULE, VERIFY_RULE)
        )
    if verifier_only:
        historical.extend(
            dict(profile, anchor_rule=VERIFY_RULE, disable_thinking_models=[verifier])
            for profile in (previous, bounded)
        )
    if max_batch_bytes or navigation_context or disabled:
        for rule in (navigation_rule, VERIFY_RULE):
            for flags in (disabled, []):
                prior = dict(bounded, anchor_rule=rule)
                if flags:
                    prior["disable_thinking_models"] = flags
                if prior not in historical:
                    historical.append(prior)
    for prior in historical:
        if prior == current:
            continue
        try:
            match = evaluate(prior)
        except DualModelCallError:
            continue
        if match[2] == frozen_digest:
            if renew_verifier:
                return _renew_verifier(
                    *match, lines, sections, parser, content_hash, endpoint, models, verifier_only
                )
            return match
    if failure is not None:
        raise failure
    return preferred


def _renew_verifier(
    prior, previous, digest, lines, sections, parser, content_hash, endpoint, models, verifier_only
):
    if len(previous) == 1:
        revised = prior.copy()
        if prior.get("anchor_rule") == COMPACT_RULE:
            revised["anchor_rule"] = VERIFY_RULE
        elif (
            prior.get("anchor_rule") == VERIFY_RULE
            and verifier_only
            and not prior.get("disable_thinking_models")
        ):
            revised["disable_thinking_models"] = [models[1].name]
        if revised != prior and plan(revised, lines, sections, *models) == previous:
            return (
                revised,
                previous,
                plan_digest(revised, parser, content_hash, endpoint, models, previous),
            )
    return prior, previous, digest


def smaller_plan(
    source, lines, sections, parser, content_hash, endpoint, models, *, frozen_digest=None
):
    """Bound one replan to four pieces. Never loop on an oversized row."""
    limit = (len(json.dumps(lines, ensure_ascii=False).encode()) + 1) // 2
    revised = dict(source, max_batch_bytes=limit)
    try:
        pieces = plan(revised, lines, sections, *models)
    except DualModelCallError:
        return None
    if 2 <= len(pieces) <= 4:
        return (
            revised,
            pieces,
            plan_digest(
                revised, parser, content_hash, endpoint, models, pieces, frozen_digest=frozen_digest
            ),
        )
    return None


def migration_plan(
    settings, names, source, lines, sections, parser, content_hash, endpoint, frozen, renew_verifier
):
    args = (lines, sections, parser, content_hash, endpoint)
    if not frozen:
        return _migration_plan(settings, names, source, *args, None, False)
    profiles = [(policy, False, None) for policy in ("wave5", "wave4", "wave3")]
    profiles.extend(("wave3", True, mode) for mode in (None, True, "prior"))
    for policy, historical, mode in profiles:
        try:
            models, matched, recover = _migration_plan(
                settings,
                names,
                dict(source, legacy_classify=mode) if mode else source,
                *args,
                frozen,
                False,
                historical_profile=historical,
                guidance_policy=policy,
            )
        except DualModelCallError:
            continue
        if matched[2] != frozen:
            continue
        if renew_verifier:
            verifier_only = (
                names[1] != names[0] and names[1] in settings.zone_a_disable_thinking_models
            )
            matched = _renew_verifier(*matched, *args, models, verifier_only)
        return models, matched, recover
    raise DualModelCallError(
        stage="plan", code="BATCH_PLAN_CHANGED", message="冻结计划与当前来源或配置不一致"
    )


def _migration_plan(
    settings,
    names,
    source,
    lines,
    sections,
    parser,
    content_hash,
    endpoint,
    frozen,
    renew_verifier,
    *,
    historical_profile=False,
    guidance_policy: review.GuidancePolicy = "wave5",
):
    """Prefer deployment-specific migration limits, preserving exact old receipts."""
    source = source.copy()
    facts = source.pop("reference_checks", [])
    notes = source.pop("review_notices", [])
    linked = source.pop("linked_excerpts", [])
    if guidance_policy == "current":
        guidance_policy = "wave5"
    if source.get("legacy_classify"):
        guidance_policy = "wave3"
    wave4_notes = source.pop("_wave4_notices", notes)
    if guidance_policy != "wave5" or historical_profile:
        notes = wave4_notes
    wave3_replay = source.pop("_wave3_replay", None)
    if guidance_policy == "wave3" or historical_profile:
        if wave3_replay is not None:
            facts = wave3_replay["reference_checks"]
            notes = wave3_replay["review_notices"]
            linked = wave3_replay["linked_excerpts"]
        else:
            facts = [
                {key: value for key, value in fact.items() if key != "extension_lines"}
                for fact in facts
            ]
            notes = [
                note
                for note in notes
                if not (note.get("code") == "NAVIGATION_PREVIEW" and "extension_lines" in note)
            ]
    baseline = settings.platform_model_budgets
    overrides = settings.zone_a_model_budgets
    args = (source, lines, sections, parser, content_hash, endpoint)
    historical_profile = historical_profile or bool(source.get("legacy_classify"))
    if not historical_profile and settings.zone_a_max_batch_bytes:
        source["table_policy"] = "group-v1"
    opts = dict(
        historical_profile=historical_profile,
        navigation_context=settings.zone_a_navigation_context,
        max_batch_bytes=settings.zone_a_max_batch_bytes,
        disable_thinking_models=settings.zone_a_disable_thinking_models,
    )
    wave5 = guidance_policy == "wave5" and not historical_profile
    index = review.build_template_index(lines) if wave5 else None
    hints = (
        ""
        if wave5
        else template_guidance(lines, historical=historical_profile, policy=guidance_policy)
    )

    def model(name, budget):
        return Model(name, budget, guidance_policy, index)

    legacy_mode = source.get("legacy_classify")
    if legacy_mode is True:
        examples = review.LEGACY_EXAMPLES
        guidance_text = review.LEGACY_GUIDANCE
        notice_rule = notices.LEGACY_RULE
    elif legacy_mode == "prior":
        examples = review.PRIOR_EXAMPLES
        guidance_text = review.LEGACY_GUIDANCE
        notice_rule = notices.LEGACY_RULE
    elif historical_profile:
        examples = review.F8A4D1E_EXAMPLES
        guidance_text = review.F8A4D1E_GUIDANCE
        notice_rule = notices.F8A4D1E_RULE
    else:
        examples = EXAMPLES
        guidance_text = GUIDANCE
        notice_rule = notices.WAVE5_RULE if wave5 else notices.RULE

    def guided_profile(models):
        text, samples = guidance_text, examples
        if wave5:
            available = min(m.budget.window - m.budget.output - m.budget.margin for m in models)
            if available < 32000:
                text = GUIDANCE.replace(review.ROUTE_CONTRACT, "")
                if available < 16000 and (facts or notes):
                    text = review.COMPACT_GUIDANCE
                    samples = dict.fromkeys(EXAMPLES, "")
            text += review.WAVE5_RULE
        return dict(source, review_guidance={k: text + v + hints for k, v in samples.items()})

    candidates = []
    if frozen and overrides and all(name in baseline for name in names):
        old = [model(name, baseline[name]) for name in names]
        # The pilot also used the disabled flag on both models.
        for profile in (source, guided_profile(old)):
            for flags in (opts["disable_thinking_models"], names):
                candidates.append((old, profile, opts | dict(disable_thinking_models=flags), False))
    models = []
    for stage, name in zip(("generate", "verify"), names, strict=True):
        budget = overrides.get(name) or baseline.get(name)
        if not budget:
            raise DualModelCallError(
                stage=stage,
                code="MODEL_WINDOW_UNKNOWN",
                message="未配置可信的后台模型窗口、输出或安全余量",
            )
        models.append(model(name, budget))
    guided = guided_profile(models)
    enabled = all(n in overrides for n in names)
    profiles = []
    if frozen:
        profiles.append(source)
        if enabled:
            legacy = legacy_review.GUIDANCE
            profiles.extend(
                [
                    dict(source, review_guidance=legacy),
                    dict(source, review_guidance={k: legacy + v for k, v in examples.items()}),
                ]
            )
    # Keep compact prompts usable on constrained deployments.
    if all(m.budget.window - m.budget.output - m.budget.margin >= 8192 for m in models):
        if frozen or not (facts or notes):
            profiles.append(guided)
        if not all(m.budget.window - m.budget.output - m.budget.margin >= 32000 for m in models):
            linked = []
        if facts and (frozen or not (notes or linked)):
            profiles.append(
                dict(
                    guided,
                    reference_checks=facts,
                    review_guidance={
                        k: v + references.RULE for k, v in guided["review_guidance"].items()
                    },
                )
            )
        if notes or linked:
            extra = (
                notices.CONTEXT_RULE
                if linked or any(n["code"] != "NAVIGATION_PREVIEW" for n in notes)
                else ""
            )
            profiles.append(
                dict(
                    guided,
                    reference_checks=facts,
                    review_notices=notes,
                    **({"linked_excerpts": linked} if linked else {}),
                    review_guidance={
                        k: v + references.RULE + notice_rule + extra
                        for k, v in guided["review_guidance"].items()
                    },
                )
            )
    elif not profiles:
        profiles.append(source)
    if all(m.budget.window - m.budget.output - m.budget.margin >= 32000 for m in models):
        # Keep every previous request available for digest-bound retries.
        latest = profiles[-1]
        guidance = {
            stage: text.removesuffix(notices.REPEAT_RULE) + review.SCOPE_RULE
            for stage, text in latest["review_guidance"].items()
        }
        guidance["verify"] += review.VERIFIER_RULE
        scoped = dict(latest, review_protocol=REVIEW_PROTOCOL, review_guidance=guidance)
        decisions = dict(
            scoped,
            decision_protocol="evidence-v1",
            review_guidance={
                "generate": guidance["generate"] + review.DECISION_RULE + review.PROPOSE_RULE,
                "verify": guidance["verify"] + review.DECISION_RULE + review.CONFIRM_RULE,
            },
        )
        if formulas := review.formula_context(lines):
            decisions["formula_context"] = formulas
        profiles = [*profiles, scoped, decisions] if frozen else [decisions]
    configurations = [opts]
    if enabled and frozen and names[1] in opts["disable_thinking_models"]:
        configurations.append(
            opts | {"disable_thinking_models": set(opts["disable_thinking_models"]) - {names[1]}}
        )
    # A pilot receipt can share the current budget and guidance. Prefer the
    # pilot in that case, preserving its original recovery policy. Additional
    # fields in the current profile make the two digest inputs distinct.
    extra_fields = profiles[-1].keys() - source.keys() - {"review_guidance"}
    prefer_live = not candidates or bool(extra_fields)
    candidates.extend(
        (models, profile, config, enabled) for profile in profiles for config in configurations
    )
    if frozen and prefer_live:
        # First configuration of the most recent profile.
        candidates.insert(0, candidates.pop(-len(configurations)))
    for candidate in candidates:
        pair, profile, config, recover = candidate
        try:
            current = plan_for_task(
                profile,
                *args[1:],
                pair,
                frozen,
                renew_verifier=renew_verifier and pair is models,
                **config,
            )
        except DualModelCallError:
            if frozen and candidate is not candidates[-1]:
                continue
            raise
        if not frozen or current[2] == frozen:
            return pair, current, recover
        if recover and len(current[1]) == 1:
            smaller = smaller_plan(current[0], *args[1:], pair, frozen_digest=frozen)
            if smaller and smaller[2] == frozen:
                return pair, smaller, recover
    return pair, current, recover
