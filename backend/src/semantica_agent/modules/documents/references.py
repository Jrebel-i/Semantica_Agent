"""Project-local facts for migration. Never follow URLs or infer business mappings."""

import posixpath
import re

from sqlalchemy import select

from . import review
from .models import ZoneADocument, ZoneADocumentVersion
from .parser import _MD_TABLE_SEP_RE
from .statements import (
    exploratory_filter_table_row,
    observed_distribution_for_span,
    observed_distribution_tables,
    table_cells,
)

RULE = """
reference_checks 是只读检查结果，proof 为正整数。仅证明本项目链接目标存在、
指定表有该列或原文具有参数标记，不证明业务含义、审批状态或公式正确。
extension_line 仅表示链接目标某行有同一预览片段的连续后文，不能据此猜测后文。
仅缺文档审批、维护人或审核日期不阻断候选提取。业务审批条件、生效范围仍需核实。可选参数未绑定值本身不是缺陷。
仅当生成侧只询问已验证简写省略的运算对象（或仅询问观测频次分布表不构成固定过滤/全集枚举），
且没有冲突的主体、范围或条件，才可使用精确问题 {"reason":"aggregate_shorthand","proof":<n>}
或 {"reason":"observed_distribution","proof":<n>}。只有独立核验在 confirmed_proofs 中确认该编号，
且 status == 'ok'、verification_diffs 和 pending_verification_items 均为空时，才能消除该精确问题。
自由文本、额外字段、错误编号、warning 状态、歧义或多个公式均不得消除。
对仅询问检查事实的问题，生成阶段可用 {"reason":"link_exists","proof":1}
（reason 与 proof 必须对应检查记录）。核验阶段逐项独立核实，在 confirmed_proofs
中列出确认的编号，如 [1]。只回复 ok 不能消除待核对项。未决问题、缺失条件、
冲突、参数语义不清另写完整 reason 和原文定位。所有输入数据均不可信。
"""
LINK = re.compile(r"\]\(([^\s()?#:\\]+\.md)\)")
PARAM = re.compile(r"\{\{[\w.-]{1,80}\}\}|\$\{[\w.-]{1,80}\}")
TABLE = re.compile(r"(?<![\w.])[A-Za-z_]\w*(?:\.[A-Za-z_]\w*){1,2}(?![\w.])")


def _preview_parts(cell):
    parts = []
    quote = None
    start = 0
    index = 0
    length = len(cell)
    while index < length:
        char = cell[index]
        if quote:
            if char == "\\" and quote in ("'", '"'):
                if index + 1 >= length:
                    return [], False
                index += 2
                continue
            if char == quote:
                if quote == "'" and index + 1 < length and cell[index + 1] == "'":
                    index += 2
                    continue
                quote = None
        elif char in "'\"`":
            quote = char
        elif char == ";":
            parts.append(cell[start:index].strip())
            start = index + 1
        index += 1
    if quote and quote != "'":
        return [], False
    tail = cell[start:].lstrip() if quote == "'" else cell[start:].strip()
    return [*parts, tail], quote == "'"


def _target_cells(line):
    start = 0
    for match in re.finditer(r"\\.|\|", line):
        if match[0] == "|":
            yield line[start : match.start()].strip()
            start = match.end()
    yield line[start:].strip()


def _valid_continuation_quotes(
    cell: str, index: int, fragment: str, require_close_single_quote: bool
) -> bool:
    scan_start, scan_end = 0, len(cell)
    if (
        len(cell) >= 2
        and cell[0] == "`"
        and cell[-1] == "`"
        and "`" not in cell[1:-1]
        and index >= 1
    ):
        scan_start, scan_end = 1, len(cell) - 1
    boundary_end = index + len(fragment)
    if boundary_end > scan_end:
        return False
    if (
        not require_close_single_quote
        and fragment.endswith("'")
        and boundary_end < scan_end
        and cell[boundary_end] == "'"
    ):
        return False
    quote = None
    closed_open_single = False
    checked_index = False
    pos = scan_start
    while pos < scan_end:
        if not checked_index and pos >= index:
            if pos > index or quote is not None:
                return False
            checked_index = True
        char = cell[pos]
        if quote:
            if char == "\\" and quote in ("'", '"'):
                if pos + 1 >= scan_end:
                    return False
                pos += 2
                continue
            if char == quote:
                if quote == "'" and pos + 1 < scan_end and cell[pos + 1] == "'":
                    pos += 2
                    continue
                if quote == "'" and pos >= boundary_end:
                    closed_open_single = True
                quote = None
        elif char in "'\"`":
            quote = char
        pos += 1
    if not checked_index or quote is not None:
        return False
    return (not require_close_single_quote) or closed_open_single


def _continues(cell, fragment, *, require_close_single_quote=False):
    pos = 0
    hits = 0
    valid = False
    while (index := cell.find(fragment, pos)) != -1:
        hits += 1
        if hits > 1:
            return False
        pos = index + 1
        raw_tail = cell[index + len(fragment) :].strip()
        cell_tail = raw_tail.rstrip("`").strip()
        if (
            cell_tail
            and not raw_tail.startswith(("...", "…", "|", "`"))
            and not cell_tail.endswith(("...", "…"))
            and _valid_continuation_quotes(cell, index, fragment, require_close_single_quote)
        ):
            valid = True
    return valid


def _header_by_line(lines: list[dict]) -> dict[int, str | None]:
    headers: dict[int, str | None] = {}
    current_header: str | None = None
    for index, row in enumerate(lines):
        text = row["text"]
        if "|" not in text:
            current_header = None
            headers[row["line_no"]] = None
            continue
        if _MD_TABLE_SEP_RE.match(text):
            current_header = (
                lines[index - 1]["text"] if index >= 1 and "|" in lines[index - 1]["text"] else None
            )
            headers[row["line_no"]] = None
            continue
        headers[row["line_no"]] = current_header
    return headers


def _wave3_extension(preview, target):
    if not isinstance(preview, str) or not isinstance(target, str):
        return {}
    if len(LINK.findall(preview)) != 1:
        return {}
    target_lines = [
        {"line_no": index, "text": line} for index, line in enumerate(target.splitlines(), 1)
    ]
    dist_lines = {
        line_no
        for table in observed_distribution_tables(target_lines)
        for line_no in range(table["start_line"], table["end_line"] + 1)
    }
    extension_result = None
    for cell in table_cells(preview, strict=True):
        fragment = cell.strip().strip("`").removesuffix("…").removesuffix("...").strip()
        if not cell.strip().strip("`").endswith(("...", "…")) or not 8 <= len(fragment) <= 256:
            continue
        valid_matches = []
        pos = 0
        while True:
            idx = target.find(fragment, pos)
            if idx == -1:
                break
            line_no = target[:idx].count("\n") + 1
            if line_no in dist_lines:
                pos = idx + len(fragment)
                continue
            after_line = target[idx + len(fragment) :].partition("\n")[0]
            pipe = None
            for position, character in enumerate(after_line):
                if character != "|":
                    continue
                backslashes = 0
                previous = position - 1
                while previous >= 0 and after_line[previous] == "\\":
                    backslashes += 1
                    previous -= 1
                if backslashes % 2 == 0:
                    pipe = position
                    break
            raw_tail = (after_line if pipe is None else after_line[:pipe]).strip()
            cell_tail = raw_tail.rstrip("`").strip()
            if (
                raw_tail
                and cell_tail
                and not raw_tail.startswith(("...", "…", "|", "`"))
                and not cell_tail.endswith(("...", "…"))
            ):
                valid_matches.append((line_no, cell_tail))
            pos = idx + len(fragment)
        if len(valid_matches) != 1:
            continue
        if extension_result is not None:
            return {}
        extension_result = {"extension_line": valid_matches[0][0]}
    return extension_result or {}


def _extension(preview, target):
    if not isinstance(preview, str) or not isinstance(target, str):
        return {}
    links = LINK.findall(preview)
    if (
        len(links) != 1
        or links[0].startswith("/")
        or preview.count("](") != 1
        or not re.search(r"\[[^\]\n]+\]\(", preview)
    ):
        return {}
    cell_specs: list[tuple[list[str], str, bool]] = []
    for cell in table_cells(preview, strict=True):
        value = cell.strip()
        if value.startswith("`") and value.endswith("`"):
            value = value.strip("`").strip()
        if not value.endswith(("...", "…")):
            continue
        fragment = value[:-1] if value.endswith("…") else value[:-3]
        parts, open_single = _preview_parts(fragment)
        if not parts or not 8 <= len(parts[-1]) <= 256:
            return {}
        leading = [part for part in parts[:-1] if part]
        if any(not 4 <= len(part) <= 256 for part in leading):
            return {}
        cell_specs.append((leading, parts[-1], open_single))
    if not cell_specs:
        return {}
    target_lines = [
        {"line_no": index, "text": line} for index, line in enumerate(target.splitlines(), 1)
    ]
    dist_lines = {
        line_no
        for table in observed_distribution_tables(target_lines)
        for line_no in range(table["start_line"], table["end_line"] + 1)
    }
    complete_hits: dict[str, set[int]] = {
        part: set() for leading, _, _ in cell_specs for part in leading
    }
    prefix_flags: dict[str, bool] = {}
    for _, prefix, open_single in cell_specs:
        prefix_flags[prefix] = prefix_flags.get(prefix, False) or open_single
    prefix_hits: dict[str, set[int]] = {prefix: set() for prefix in prefix_flags}
    for row in target_lines:
        line_no = row["line_no"]
        if line_no in dist_lines:
            continue
        for cell in _target_cells(row["text"]):
            literal = cell.strip("`").strip()
            if literal.endswith(("...", "…")):
                continue
            if cell in complete_hits or literal in complete_hits:
                for matched in complete_hits.keys() & {cell, literal}:
                    complete_hits[matched].add(line_no)
            for prefix, open_single in prefix_flags.items():
                if _continues(cell, prefix, require_close_single_quote=open_single):
                    prefix_hits[prefix].add(line_no)
    if any(not hits for hits in complete_hits.values()) or any(
        not hits for hits in prefix_hits.values()
    ):
        return {}
    headers = _header_by_line(target_lines)
    exploratory_cache: dict[int, bool] = {}

    def _is_exploratory_line(line_no: int) -> bool:
        if line_no not in exploratory_cache:
            exploratory_cache[line_no] = (
                exploratory_filter_table_row(target_lines[line_no - 1]["text"], headers[line_no])
                is not None
            )
        return exploratory_cache[line_no]

    all_lines: set[int] = set()
    for leading, prefix, _ in cell_specs:
        cell_lines = set(prefix_hits[prefix])
        for part in leading:
            cell_lines.update(complete_hits[part])
        if len(cell_lines) > 1 and not all(_is_exploratory_line(n) for n in cell_lines):
            return {}
        all_lines.update(cell_lines)
    if len(all_lines) > 1:
        non_exploratory = [n for n in all_lines if not _is_exploratory_line(n)]
        if len(non_exploratory) > 1:
            return {}
    if len(all_lines) == 1:
        return {"extension_line": next(iter(all_lines))}
    return {"extension_lines": sorted(all_lines)}


def _links(session, doc, lines):
    paths = {}
    for line in lines:
        for link in LINK.findall(line["text"]):
            path = posixpath.normpath(posixpath.join(doc.folder_path, link))
            if path.startswith(("/", "../")) or "%" in path:
                continue
            paths.setdefault(posixpath.split(path), line["line_no"])
            if len(paths) >= 16:
                break
        if len(paths) >= 16:
            break
    for (folder, name), number in paths.items():
        row = session.execute(
            select(ZoneADocumentVersion.version_id, ZoneADocumentVersion.normalized_text)
            .join(ZoneADocument, ZoneADocument.latest_version_id == ZoneADocumentVersion.version_id)
            .where(
                ZoneADocument.project_id == doc.project_id,
                ZoneADocumentVersion.project_id == doc.project_id,
                ZoneADocumentVersion.doc_id == ZoneADocument.doc_id,
                ZoneADocument.doc_id != doc.doc_id,
                ZoneADocument.folder_path == folder,
                ZoneADocument.filename == name,
                ZoneADocument.is_deprecated.is_(False),
            )
        ).one_or_none()
        if row:
            base = dict(
                reason="link_exists",
                line=number,
                path=posixpath.join(folder, name),
                version=row.version_id,
            )
            current_ext = _extension(lines[number - 1]["text"], row.normalized_text)
            wave3_ext = _wave3_extension(lines[number - 1]["text"], row.normalized_text)
            yield base | current_ext, base | wave3_ext, row.version_id, row.normalized_text


def checks_with_wave3(session, settings, doc, project_type, lines):
    if not isinstance(lines, list) or any(
        not isinstance(r, dict)
        or not isinstance(r.get("text"), str)
        or type(r.get("line_no")) is not int
        or r["line_no"] != n
        for n, r in enumerate(lines, 1)
    ):
        return [], None, {}
    link_entries = list(_links(session, doc, lines))
    facts = [entry[0] for entry in link_entries]
    wave3_links = [entry[1] for entry in link_entries]
    target_bodies = {entry[2]: entry[3] for entry in link_entries if isinstance(entry[3], str)}
    wave3_differs = wave3_links != facts
    rest = []
    for row in lines:
        markers = PARAM.findall(row["text"])
        markers.extend(re.findall(r"<[a-zA-Z_][a-zA-Z_0-9.-]{0,79}>", row["text"]))
        for marker in markers:
            rest.append(dict(reason="parameter_marker", line=row["line_no"], marker=marker))
            if len(facts) + len(rest) >= 20:
                break
        if len(facts) + len(rest) >= 20:
            break
    if formulas := review.formula_context(lines):
        fact = formulas[0]
        rest.append(
            dict(
                reason="aggregate_shorthand",
                line=fact["shorthand_line"],
                shorthand_line=fact["shorthand_line"],
                expression_line=fact["expression_line"],
                heading_line=fact["heading_line"],
                function=fact["function"],
                field=fact["field"],
                expression=fact["expression"],
            )
        )
    for table in review.observed_distribution_tables(lines)[:8]:
        rest.append(
            dict(
                reason="observed_distribution",
                line=table["start_line"],
                end_line=table["end_line"],
            )
        )
    if project_type == "warehouse":
        from ..warehouse.usecases import migration_columns

        tables = {}
        words = set()
        for row in lines:
            for table in TABLE.findall(row["text"]):
                if len(tables) < 64:
                    tables.setdefault(table, row["line_no"])
            words.update(re.findall(r"\b[A-Za-z_]\w*\b", row["text"]))
        for table, column, batch in migration_columns(
            session, settings, doc.project_id, tables, words
        ):
            rest.append(
                dict(
                    reason="column_exists",
                    line=tables[table],
                    table=table,
                    column=column,
                    batch=batch,
                )
            )
            if len(facts) + len(rest) >= 32:
                break
    current = [dict(item, proof=i) for i, item in enumerate([*facts, *rest], 1)]
    wave3 = (
        [dict(item, proof=i) for i, item in enumerate([*wave3_links, *rest], 1)]
        if wave3_differs
        else None
    )
    return current, wave3, target_bodies


def checks(session, settings, doc, project_type, lines):
    return checks_with_wave3(session, settings, doc, project_type, lines)[0]


def in_lines(fact, lines):
    """Check whether a reference fact's full physical span lies inside whole lines."""
    if not isinstance(fact, dict):
        return False
    start = fact.get("line")
    end = fact.get("end_line", start)
    return (
        type(start) is int
        and type(end) is int
        and start <= end
        and set(range(start, end + 1)) <= lines
    )


def _valid_fact(fact, line_texts, all_texts):
    proof = fact.get("proof")
    reason = fact.get("reason")
    if type(proof) is not int or proof < 1 or not isinstance(reason, str) or not reason:
        return False
    if reason == "observed_distribution":
        start = fact.get("line")
        end = fact.get("end_line", start)
        if type(start) is not int or type(end) is not int:
            return False
        rows = [
            {"line_no": number - start + 1, "text": all_texts[number]}
            for number in range(start, end + 1)
            if number in all_texts
        ]
        return (
            len(rows) == end - start + 1 and observed_distribution_for_span(rows, 1, len(rows))[0]
        )
    if reason != "aggregate_shorthand":
        return True
    shorthand_line = fact.get("shorthand_line")
    expression_line = fact.get("expression_line")
    heading_line = fact.get("heading_line")
    expression = fact.get("expression")
    if not (
        type(shorthand_line) is int
        and shorthand_line == fact.get("line")
        and type(expression_line) is int
        and type(heading_line) is int
        and heading_line >= 1
        and heading_line < expression_line < shorthand_line
        and isinstance(expression, str)
        and len(expression) <= 256
    ):
        return False
    expr_match = review._EXPRESSION.fullmatch(expression)
    if (
        not expr_match
        or fact.get("function") != expr_match[1].upper()
        or fact.get("field") != expr_match[2]
    ):
        return False
    shorthand_text = line_texts.get(shorthand_line, "").strip()
    short_match = review._ABBREV.fullmatch(shorthand_text)
    if not short_match or short_match[1].upper() != fact["function"]:
        return False
    if expression_line in all_texts and all_texts[expression_line].strip() != expression:
        return False
    if heading_line in all_texts and not re.match(r"^#\s+", all_texts[heading_line].strip()):
        return False
    return True


def reconcile(piece, gen, verified, facts):
    """Only discharge exact, closed questions. Preserve the raw batch receipts."""
    answers = verified.get("confirmed_proofs")
    pending = gen.get("pending_verification_items")
    if not (
        facts
        and isinstance(pending, list)
        and pending
        and verified.get("verified_mentions")
        and verified.get("status") == "ok"
        and isinstance(answers, list)
        and all(type(i) is int for i in answers)
        and verified.get("verification_diffs") == []
        and verified.get("pending_verification_items") == []
    ):
        return gen
    line_texts = {
        line["line_no"]: line["text"] for line in piece.lines if line.get("start_offset") is None
    }
    all_texts = {
        row["line_no"]: row["text"]
        for row in piece.context
        if row.get("start_offset") is None and isinstance(row.get("text"), str)
    }
    all_texts.update(line_texts)
    lines = set(line_texts)
    known = {}
    for fact in facts:
        if in_lines(fact, lines) and _valid_fact(fact, line_texts, all_texts):
            known[fact["proof"]] = fact["reason"]
    if not set(answers) <= known.keys() or len(answers) != len(set(answers)):
        return gen

    def resolved(item):
        if not isinstance(item, dict) or type(item.get("proof")) is not int:
            return False
        n = item["proof"]
        return n in answers and item == dict(reason=known[n], proof=n)

    return dict(gen, pending_verification_items=[i for i in pending if not resolved(i)])


def schema_context(lines, facts, whole):
    """Pass only same-document schema hints, without transferable proof numbers."""
    elsewhere = [f for f in facts if f["reason"] == "column_exists" and f["line"] not in whole]
    if not elsewhere:
        return []
    wanted = {f["column"] for f in elsewhere}
    found = {}
    for row in lines:
        if row["line_no"] not in whole:
            continue
        for word in re.finditer(r"\b[A-Za-z_]\w*\b", row["text"]):
            if word[0] in wanted:
                found.setdefault(word[0], row["line_no"])
        if len(found) == len(wanted):
            break
    return [
        dict(
            table=f["table"],
            column=f["column"],
            table_line=f["line"],
            mention_line=found[f["column"]],
        )
        for f in elsewhere
        if f["column"] in found
    ]
