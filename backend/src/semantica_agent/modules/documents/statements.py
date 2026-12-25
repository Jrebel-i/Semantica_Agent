"""Common S04/S16 guards for statements that cannot be silently discarded."""

import re
import unicodedata

STATEMENT_ROLES = {
    "definition": "primary_def",
    "formula": "formula",
    "exception": "boundary_patch",
    "boundary": "boundary_patch",
    "enum": "enum_dict",
    "filter": "primary_def",
    "process": "context",
    "scenario": "context",
    "reference": "context",
    "skip": "note",
}
TRIAGE_BY_ROLE = {
    "primary_def": {"DEFINITIONAL", "DISCUSSION_OR_TEMPORAL"},
    "formula": {"DEFINITIONAL", "DISCUSSION_OR_TEMPORAL"},
    "boundary_patch": {"DEFINITIONAL", "DISCUSSION_OR_TEMPORAL"},
    "enum_dict": {"DEFINITIONAL", "DISCUSSION_OR_TEMPORAL"},
    "context": {"SCENARIO_CONTEXT"},
    "note": {"SKIP_DISTILL"},
}
STRUCTURED_TYPES = frozenset({"definition", "formula", "enum", "filter", "exception", "boundary"})
NARRATIVE_TYPES = frozenset({"process", "scenario", "reference", "skip"})

ROUTE_CONTRACT = (
    "Closed route sets only. triage_category is one of DEFINITIONAL, "
    "DISCUSSION_OR_TEMPORAL, SCENARIO_CONTEXT, SKIP_DISTILL. statement_type is one of "
    "definition, formula, enum, filter, exception, boundary, process, scenario, reference, skip. "
    "mention_role is one of primary_def, formula, boundary_patch, enum_dict, context, note. "
    "Never invent condition, field_source, table_reference, aggregation, time_semantics, "
    "dimension, or source_ranking. Use DEFINITIONAL, or DISCUSSION_OR_TEMPORAL only for a real "
    "change or dispute, for definition->primary_def, formula->formula, enum->enum_dict, "
    "filter->primary_def, exception/boundary->boundary_patch. Fixed and parameterized filters "
    "such as event_date >= <start_date> are filter/primary_def. Use SCENARIO_CONTEXT for "
    "process/scenario/reference->context only when it is pure flow, scenario-metric membership, "
    "or an approved Zone C topic reference. reference only pairs with SCENARIO_CONTEXT + context. "
    "Use SKIP_DISTILL for skip->note for provenance notes, physical table or field source "
    "listings without business rules, Zone A navigation previews, and observed "
    "frequency/distribution tables without normative rules. Clean 涉及字段/涉及表 source rows "
    "are verbatim skip/note/SKIP_DISTILL. SUM(...) shorthand "
    "without a full operand is definition/primary_def/DEFINITIONAL, never aggregation or skip. "
    "Dimension or time semantics attached "
    "to a metric are definition/primary_def/DEFINITIONAL, or formula/formula/DEFINITIONAL when "
    "part of a complete formula. "
    "skip/note/SKIP_DISTILL source lists, navigation previews and provenance notes must copy the "
    "original line verbatim as summary_claim. Never paraphrase or add usage explanations. "
    "process/scenario/reference/skip effective_from and effective_to are always null. "
    "Anchor each table mention to only the continuous rows that support its claim, with scope, "
    "effective dates and exceptions anchored to their own rows. "
    "Role mapping is definition/filter->primary_def, formula->formula, enum->enum_dict, "
    "exception/boundary->boundary_patch, process/scenario/reference->context, skip->note."
)


def derive_statement_route(
    statement_type: str,
    *,
    temporal_change: bool,
    applicable_scope: str,
    effective_from: str | None,
) -> tuple[str, str]:
    role = STATEMENT_ROLES[statement_type]

    if role == "note":
        if temporal_change:
            raise ValueError("INVALID_TEMPORAL_ROUTE")
        return role, "SKIP_DISTILL"

    if role == "context":
        if temporal_change:
            raise ValueError("INVALID_TEMPORAL_ROUTE")
        return role, "SCENARIO_CONTEXT"

    if temporal_change:
        if not (applicable_scope.strip() and (effective_from or "").strip()):
            raise ValueError("INCOMPLETE_TEMPORAL_ROUTE")

        return role, "DISCUSSION_OR_TEMPORAL"

    return role, "DEFINITIONAL"


def validate_statement_route(item, *, allow_defaults=True):
    triage = str(item.get("triage_category") or "").strip()
    statement = statement_type(item)
    role = item.get("mention_role")
    if allow_defaults:
        if not statement:
            statement = {"SCENARIO_CONTEXT": "process", "SKIP_DISTILL": "skip"}.get(triage, "")
        if role in (None, ""):
            role = STATEMENT_ROLES.get(statement, "primary_def")
    else:
        if not statement or statement not in STATEMENT_ROLES:
            return (str(triage or ""), str(role or ""), statement), False
        if not role or role != STATEMENT_ROLES[statement]:
            return (str(triage or ""), str(role or ""), statement), False
    role = str(role or "").strip()
    valid = (
        role in TRIAGE_BY_ROLE
        and (not statement or STATEMENT_ROLES.get(statement) == role)
        and triage in TRIAGE_BY_ROLE.get(role, set())
    )
    return (triage, role, statement), valid


_FORMULA_CALL = re.compile(r"(?<![A-Za-z0-9_])(?:SUM|AVG|MIN|MAX|COUNT)\s*\(", re.I)
_COMPARE_OP = re.compile(r"[=<>≤≥≠]|!=|==")
_ASCII_QUALIFIERS = re.compile(
    r"(?<![A-Za-z0-9_])(?:no|not|cannot|never|except\w*|exclud\w*|unless|without|only|if|but|"
    r"until|before|after|since|effective|valid|must|per|subject to)(?![A-Za-z0-9_])|n't\b",
    re.I,
)
_TECH_TOKEN = re.compile(
    r"(?<![A-Za-z0-9_-])(?:[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+|"
    r"(?=[A-Za-z0-9_]*_)(?=[A-Za-z0-9_]*[0-9])[A-Za-z_][A-Za-z0-9_]*|"
    r"[A-Z]{2,}[A-Z0-9]*(?:-[A-Z0-9]+){2,})(?![A-Za-z0-9_-])"
)
_EXPLICIT_DATE = re.compile(r"\d{4}[-年/.]\d{1,2}(?:[-月/.]\d{1,2}日?)?")
_PLACEHOLDER = re.compile(
    r"(?<![\w=<>≤≥≠+\-*/])"
    r"(?:\{\{[A-Za-z_][\w.-]{0,79}\}\}|\$\{[A-Za-z_][\w.-]{0,79}\}|<[A-Za-z_][\w.-]{0,79}>)"
    r"(?![\w=<>≤≥≠+\-*/])"
)
_OBS_SPAN = re.compile(
    r"(?<![A-Za-z0-9_.+\-−–—/])"
    r"(?:\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}(?::\d{2})?)?"
    r"|(?:[约~≈]\s*)?[+\-−–—]?\d+(?:[,./\-−–—]\d+)*(?:\s*(?:%|％|次|条|笔|个))?)"
    r"(?![A-Za-z0-9_.+\-−–—/])"
)
_NARRATIVE_SUBSTANTIVE = re.compile(
    r"需(?!要查阅详情)|"
    r"(?<![供对响适反效相回接呼])应|"
    r"口径(?!说明$|概览$|索引$|列表$|导航$)|"
    r"包括|包含|草案|待定|争议|冲突|分歧|讨论|变更|定义|公式|枚举|边界|"
    r"(?<![A-Za-z0-9_])(?:draft|enum|boundary|temporal|discussion|filter|definition|formula)(?![A-Za-z0-9_])",
    re.I,
)
_OBS_ARITH_WORD = re.compile(
    r"乘以|除以|加上|减去|相加|相减|相乘|相除|计算结果|合计|总计|折算|抵扣|起|"
    r"(?<![A-Za-z0-9_])(?:plus|minus|times|divided|mod)(?![A-Za-z0-9_])",
    re.I,
)
_OBS_SAFE_PUNCT = frozenset("，,。；;：:、")
_ANGLE_PARAM_INTRO = re.compile(
    r"(?:填写|输入|指定|传入|替换|占位符|参数|变量|"
    r"(?<![A-Za-z0-9_.])(?:parameter|placeholder))(?:\s*[:：])?\s*$",
    re.I,
)
_ANGLE_PARAM_TAIL = re.compile(r"^(?:\s*(?:参数|值|区间|日期|时间|占位符))?\s*[。.;；，,]*$")


_EMPTY_PLACEHOLDER = re.compile(r"^[（(]\s*未检测\s*[）)]$")


def _is_empty_placeholder_row(text: str) -> bool:
    if "|" not in text or "未检测" not in text:
        return False
    cells = _table_cells(text, strict=True)
    values = [cell for cell in cells if cell not in {"", "—", "-"}]
    return bool(values) and all(_EMPTY_PLACEHOLDER.fullmatch(cell) for cell in values)


def narrative_restricted(
    text: str, *, statement_type: str = "", allowed_observation_tokens=None, _check_table=True
) -> bool:
    cleaned = unicodedata.normalize("NFKC", text).strip()
    if not cleaned:
        return True
    if statement_type == "skip" and _is_empty_placeholder_row(cleaned):
        return False
    if statement_type == "skip":
        if _check_table and extract_observed_distribution_tokens(cleaned)[0]:
            return False
        if allowed_observation_tokens:
            allowed = {unicodedata.normalize("NFKC", t).strip() for t in allowed_observation_tokens}

            def _strip_obs(match):
                token = match.group(0)
                if token not in allowed:
                    return token
                before = cleaned[: match.start()]
                after = cleaned[match.end() :]
                if re.search(r"[/÷*×+\-−–—^=<>≤≥≠][^\w]*$", before) or re.match(
                    r"[^\w]*(?:[/÷*×+\-−–—^=<>≤≥≠]|起)", after
                ):
                    return token
                return " "

            cleaned = _OBS_SPAN.sub(_strip_obs, cleaned)
            if _OBS_ARITH_WORD.search(cleaned) or not all(
                ch.isalpha() or ch.isspace() or ch in _OBS_SAFE_PUNCT for ch in cleaned
            ):
                return True
    if _FORMULA_CALL.search(cleaned):
        return True
    if statement_type == "process":
        cleaned = re.sub(r"^\s*\d+[.)、]\s+", "", cleaned, flags=re.M)
    if statement_type == "reference":
        cleaned = re.sub(r"\]\([^\s)]+\)", "]", cleaned)
    elif statement_type == "skip":
        cleaned = re.sub(r"\]\((?!//)[^\s()?#:\\]+\.md\)", "]", cleaned)
    cleaned = _TECH_TOKEN.sub(
        lambda m: (
            m.group(0)
            if QUALIFIERS.search(m.group(0)) or _ASCII_QUALIFIERS.search(m.group(0))
            else re.sub(r"\d+", "", m.group(0))
        ),
        cleaned,
    )
    cleaned = re.sub(r"(?<![不否无未非仅])无限制", "", cleaned)

    def _strip_placeholder(match):
        token = match.group(0)
        if QUALIFIERS.search(token) or _ASCII_QUALIFIERS.search(token):
            return token
        before = cleaned[: match.start()]
        after = cleaned[match.end() :]
        if re.search(r"[=<>≤≥≠+\-−–—*/^][^\w]*$", before) or re.match(
            r"[^\w]*[=<>≤≥≠+\-−–—*/^]", after
        ):
            return token
        if token.startswith("<"):
            if not _ANGLE_PARAM_TAIL.fullmatch(after):
                return token
            if before.strip() and not _ANGLE_PARAM_INTRO.search(before):
                return token
        return ""

    cleaned = _PLACEHOLDER.sub(_strip_placeholder, cleaned)
    return bool(
        QUALIFIERS.search(cleaned)
        or _ASCII_QUALIFIERS.search(cleaned)
        or _COMPARE_OP.search(cleaned)
        or _FORMULA_CALL.search(cleaned)
        or re.search(r"[0-9%％]", cleaned)
        or (statement_type != "reference" and CITATION.search(cleaned))
        or _NARRATIVE_SUBSTANTIVE.search(cleaned)
    )


_OBS_FILTER_VALUE_HEADER = re.compile(
    r"^(?:值组合|筛选值|过滤值|filter[ _]values?|value[ _]combination)$",
    re.I,
)
_SQL_IDENT = r"[A-Za-z_][A-Za-z0-9_.]*"
_SQL_LIT = r"(?:'[^'\n]*'|-?\d+(?:\.\d+)?)"
_OBS_SQL_COMPLETE = re.compile(
    rf"^(?:{_SQL_IDENT}\s*(?:<>|!=|<=|>=|=|<|>)\s*{_SQL_LIT}"
    rf"|(?:NOT\s+)?{_SQL_IDENT}\s+(?:NOT\s+)?LIKE\s+'[^'\n]*'"
    rf"|{_SQL_IDENT}\s+IS\s+(?:NOT\s+)?NULL"
    rf"|(?:NOT\s+)?{_SQL_IDENT}\s+(?:NOT\s+)?IN\s*\(\s*{_SQL_LIT}(?:\s*,\s*{_SQL_LIT})*\s*\))$",
    re.I,
)
_OBS_SQL_TRUNCATED = re.compile(
    rf"^(?:NOT\s+)?{_SQL_IDENT}\s+(?:NOT\s+)?IN\s*\(\s*"
    rf"(?:{_SQL_LIT}\s*,\s*)*(?:'[^'\n]*|{_SQL_LIT})?$",
    re.I,
)
_PREVIEW_IDENT = r"[A-Za-z_][A-Za-z0-9_]*"
_OBS_SQL_OR_TRUNCATED = re.compile(
    rf"^{_PREVIEW_IDENT}\s+(?:NOT\s+)?IN\s*\(\s*{_SQL_LIT}(?:\s*,\s*{_SQL_LIT})*\s*\)"
    rf"\s+OR\s+{_PREVIEW_IDENT}(?:\.\.\.|…)$",
    re.I | re.ASCII,
)
_PREVIEW_OP = r"(?:<>|!=|<=|>=|=|<|>)"
_PREVIEW_LIT = r"(?:'[\w .:-]+'|-?\d+(?:\.\d+)?)"
_PREVIEW_IN = rf"\s+(?:NOT\s+)?IN\s*\(\s*{_PREVIEW_LIT}(?:\s*,\s*{_PREVIEW_LIT})*\s*\)"
_PREVIEW_IN_TRUNCATED = (
    rf"\s+(?:NOT\s+)?IN\s*\(\s*(?:{_PREVIEW_LIT}\s*,\s*)*(?:'[\w .:-]*|{_PREVIEW_LIT})?"
)
_SIMPLE_TEST = rf"{_PREVIEW_IDENT}(?:\s*{_PREVIEW_OP}\s*{_PREVIEW_LIT}|{_PREVIEW_IN})"
_OBS_SQL_CASE_TRUNCATED = re.compile(
    rf"CASE\s+WHEN\s+(?:{_SIMPLE_TEST}\s+THEN\s+'[\w .:-]+"
    rf"|{_PREVIEW_IDENT}{_PREVIEW_IN_TRUNCATED})(?:\.\.\.|…)",
    re.I,
)
_PREVIEW_FORBIDDEN = re.compile(r"\b(?:ELSE|END|AND|OR|SELECT|UNION)\b|--|/\*|\*/", re.I)


def _quoted_segments_clean(cell: str) -> bool:
    parts = cell.split("'")
    for segment in parts[1::2]:
        if QUALIFIERS.search(segment) or _ASCII_QUALIFIERS.search(segment):
            return False
    return True


def _is_observed_case_truncated(cell: str) -> bool:
    return bool(
        _OBS_SQL_CASE_TRUNCATED.fullmatch(cell)
        and not _PREVIEW_FORBIDDEN.search(cell)
        and not _FORMULA_CALL.search(cell)
        and _quoted_segments_clean(cell)
    )


def _is_observed_or_truncated(cell: str) -> bool:
    return bool(
        _OBS_SQL_OR_TRUNCATED.fullmatch(cell)
        and not re.search(
            r"\b(?:ELSE|END|AND|SELECT|UNION|WHERE|FROM|JOIN|HAVING|LIMIT|AS|IN)\b(?=\.{3}|…)|--|/\*|\*/|;",
            cell,
            re.I,
        )
        and len(re.findall(r"\bOR\b", cell, re.I)) == 1
        and not _FORMULA_CALL.search(cell)
        and _quoted_segments_clean(cell)
    )


def _is_observed_sql_predicate(cell: str) -> bool:
    stripped = unicodedata.normalize("NFKC", cell).strip().strip("`").strip()
    if not stripped:
        return False
    if _is_observed_case_truncated(stripped) or _is_observed_or_truncated(stripped):
        return True
    if stripped.endswith(("...", "…")):
        body = stripped.rstrip(".…").strip()
        return bool(body and _OBS_SQL_TRUNCATED.fullmatch(body))
    return bool(_OBS_SQL_COMPLETE.fullmatch(stripped))


def extract_observed_distribution_tokens(text: str) -> tuple[bool, frozenset[str]]:
    normalized = unicodedata.normalize("NFKC", text)
    rows = [
        {"line_no": index, "text": line} for index, line in enumerate(normalized.splitlines(), 1)
    ]
    tables = _observed_distribution_tables(rows)
    covered = {n for t in tables for n in range(t["start_line"], t["end_line"] + 1)}
    if not tables or any(row["text"].strip() and row["line_no"] not in covered for row in rows):
        return False, frozenset()

    allowed_tokens = set()
    for table in tables:
        start = table["start_line"]
        headers = _table_cells(rows[start - 1]["text"])
        if not headers or any(_RULE_HEADER.search(h) for h in headers):
            return False, frozenset()
        numeric_columns = _distribution_columns(headers)
        if any(
            narrative_restricted(
                _DIST_UNIT_SUFFIX.sub("", h) if col in numeric_columns else h,
                statement_type="skip",
                _check_table=False,
            )
            for col, h in enumerate(headers)
        ):
            return False, frozenset()
        sample_date_columns = {
            col
            for col, h in enumerate(headers)
            if _SAMPLE_DATE_HEADER.fullmatch(h.strip()) and not _RULE_HEADER.search(h)
        }
        filter_value_columns = {
            col for col, h in enumerate(headers) if _OBS_FILTER_VALUE_HEADER.fullmatch(h.strip())
        }
        for row in rows[start + 1 : table["end_line"]]:
            cells = _table_cells(row["text"])
            if len(cells) != len(headers):
                return False, frozenset()
            for col, val in enumerate(cells):
                stripped = val.strip("`").strip()
                if not stripped or stripped in {"—", "-"}:
                    continue
                if (col in numeric_columns and _NUMERIC_CELL.fullmatch(stripped)) or (
                    col in sample_date_columns and _ISO_DATE_CELL.fullmatch(stripped)
                ):
                    allowed_tokens.add(stripped)
                elif col in filter_value_columns:
                    if not _is_observed_sql_predicate(val):
                        return False, frozenset()
                elif narrative_restricted(val, statement_type="skip", _check_table=False):
                    return False, frozenset()
    return True, frozenset(allowed_tokens)


def observed_distribution_for_span(
    lines: list[dict], start_line: int, end_line: int
) -> tuple[bool, frozenset[str]]:
    if not (1 <= start_line <= end_line <= len(lines)):
        return False, frozenset()
    original = "\n".join(row["text"] for row in lines[start_line - 1 : end_line])
    nonempty = [i for i in range(start_line, end_line + 1) if lines[i - 1]["text"].strip()]
    if not nonempty:
        return False, frozenset()
    for table in _observed_distribution_tables(lines):
        data_start = table["start_line"] + 2
        if data_start <= nonempty[0] and nonempty[-1] <= table["end_line"]:
            header = lines[table["start_line"] - 1]["text"]
            sep = lines[table["start_line"]]["text"]
            body = "\n".join(lines[i - 1]["text"] for i in nonempty)
            return extract_observed_distribution_tokens(f"{header}\n{sep}\n{body}")
        if start_line == table["start_line"] and end_line <= table["end_line"]:
            if end_line >= data_start:
                return extract_observed_distribution_tokens(original)
            full_table = "\n".join(
                lines[i - 1]["text"] for i in range(table["start_line"], table["end_line"] + 1)
            )
            return extract_observed_distribution_tokens(full_table)
    return False, frozenset()


def is_observed_distribution_header(text: str) -> bool:
    if not isinstance(text, str) or "\n" in text or "\r" in text:
        return False
    headers = _table_cells(text)
    return bool(
        headers
        and _distribution_columns(headers)
        and not any(_RULE_HEADER.search(header) for header in headers)
    )


def is_observed_distribution_rows(text: str, header_text: str | None = None) -> bool:
    if header_text and "\n" in header_text:
        header, separator = header_text.split("\n", 1)
        cells = table_cells(header)
        return bool(
            text in (header, header_text)
            and _MD_TABLE_SEP_RE.fullmatch(separator)
            and len(cells) == len(table_cells(separator))
            and _distribution_columns(cells)
            and not any(_RULE_HEADER.search(h) for h in cells)
        )
    if extract_observed_distribution_tokens(text)[0]:
        return True
    if not header_text or "\n" in header_text or "\r" in header_text or "|" not in header_text:
        return False
    headers = _table_cells(header_text)
    if not headers:
        return False
    sep = "|" + "|".join("---" for _ in headers) + "|"
    return extract_observed_distribution_tokens(f"{header_text}\n{sep}\n{text}")[0]


def is_observed_distribution_text(text: str) -> bool:
    return extract_observed_distribution_tokens(text)[0]


_PREVIEW_HEADER = re.compile(
    r"^(?:表达式|公式|计算(?:式|表达式)?|WHERE(?:\([^)]*\))?|过滤(?:条件)?|筛选(?:条件)?|"
    r"可拆维度|维度|预览|摘要|expression|formula|where|filter|dimensions?|preview|summary)$",
    re.I,
)
_ID_HEADER = re.compile(r"^(?:指纹|fingerprint|variant_?id|变体(?:编号|id)?|id)$", re.I)
_SQL_PREVIEW_START = re.compile(
    r"^(?:(?:SUM|AVG|MIN|MAX|COUNT|COALESCE|NULLIF|ROUND|CAST|IF)\s*\(|"
    r"CASE\s+WHEN\b|[A-Za-z_][A-Za-z0-9_]*[._][A-Za-z0-9_.]+)",
    re.I,
)


def _is_clean_where_preview(value: str) -> bool:
    if _PREVIEW_FORBIDDEN.search(value) or _FORMULA_CALL.search(value):
        return False
    if _is_observed_case_truncated(value):
        return True
    parts = [part.strip() for part in value.split(";")]
    if not all(
        re.fullmatch(_SIMPLE_TEST, part, re.I) and _quoted_segments_clean(part)
        for part in parts[:-1]
    ):
        return False
    last = parts[-1]
    if last.endswith(("...", "…")):
        last = last[:-3] if last.endswith("...") else last[:-1]
        if re.fullmatch(rf"{_PREVIEW_IDENT}\s*{_PREVIEW_OP}\s*'[\w .:-]*", last):
            return _quoted_segments_clean(last)
        if _OBS_SQL_TRUNCATED.fullmatch(last) and re.fullmatch(r"[\w'.,() :-]+", last):
            return _quoted_segments_clean(last)
    return bool(re.fullmatch(_SIMPLE_TEST, last, re.I) and _quoted_segments_clean(last))


_PROPERTY_SOURCE_HEADERS = frozenset(
    {("项目", "口径"), ("项目", "内容"), ("属性", "说明"), ("项", "值")}
)
_PROPERTY_TABLE_KEYS = frozenset({"数据表"})
_PROPERTY_FIELD_KEYS = frozenset({"物理字段"})
_PROPERTY_SQL_KEYWORDS = frozenset(
    "SELECT WHERE AND OR CASE WHEN THEN ELSE END IN NULL AS FROM JOIN NOT IS LIKE".split()
)


def is_property_source_header(header_text: str | None) -> bool:
    return bool(
        header_text and tuple(table_cells(header_text, strict=True)) in _PROPERTY_SOURCE_HEADERS
    )


def _is_clean_property_source_row(headers: list[str], cells: list[str]) -> bool:
    if tuple(headers) not in _PROPERTY_SOURCE_HEADERS or len(cells) != 2:
        return False
    key, value = cells
    if key in _PROPERTY_TABLE_KEYS:
        pattern = rf"{_PREVIEW_IDENT}(?:\.{_PREVIEW_IDENT}){{1,2}}"
    elif key in _PROPERTY_FIELD_KEYS:
        pattern = _PREVIEW_IDENT
    else:
        return False
    match = re.fullmatch(rf"(?:`({pattern})`|({pattern}))", value)
    return bool(match) and all(
        part.upper() not in _PROPERTY_SQL_KEYWORDS
        and not QUALIFIERS.search(part)
        and not _ASCII_QUALIFIERS.search(part)
        for part in (match[1] or match[2]).split(".")
    )


def is_clean_field_source_row(row_text: str, header_text: str | None) -> bool:
    if not header_text or "\n" in header_text or "|" not in header_text:
        return False
    headers = _table_cells(header_text, strict=True)
    cells = _table_cells(row_text, strict=True)
    if len(headers) != len(cells) or len(headers) not in {2, 3}:
        return False
    if tuple(headers) in _PROPERTY_SOURCE_HEADERS:
        return not re.search(r"[\r\n]", header_text + row_text) and _is_clean_property_source_row(
            headers, cells
        )
    normalized = [header.strip().casefold() for header in headers]
    if not (
        normalized[0] in {"字段", "field", "column"}
        and normalized[1] in {"表", "来源表", "source table", "source_table", "table"}
        and (len(normalized) == 2 or normalized[2] in {"用途", "usage", "note", "备注"})
    ):
        return False
    field_cell = cells[0].strip("`").strip()
    table_cell = cells[1].strip("`").strip()
    parts = table_cell.split(".")
    if len(parts) not in {2, 3} or any(
        not re.fullmatch(_PREVIEW_IDENT, part)
        or QUALIFIERS.search(part)
        or _ASCII_QUALIFIERS.search(part)
        for part in [field_cell, *parts]
    ):
        return False
    return (
        len(cells) == 2
        or cells[2] in {"", "—", "-"}
        or not narrative_restricted(cells[2], statement_type="skip", _check_table=False)
    )


def is_clean_table_source_line(row_text: str, section_title: str | None) -> bool:
    if not isinstance(section_title, str):
        return False
    title = unicodedata.normalize("NFKC", section_title).strip()
    title = re.sub(r"^#+\s*", "", title).strip()
    if title != "涉及表" or not isinstance(row_text, str) or "\n" in row_text or "\r" in row_text:
        return False
    match = re.fullmatch(r"\s*[-*+]\s+(?:(`([^`\n]+)`)|([^\s]+))\s*", row_text)
    if not match:
        return False
    token = match.group(2) or match.group(3)
    parts = token.split(".")
    return len(parts) in {2, 3} and all(
        re.fullmatch(_PREVIEW_IDENT, part)
        and not QUALIFIERS.search(part)
        and not _ASCII_QUALIFIERS.search(part)
        for part in parts
    )


def is_clean_navigation_preview_row(row_text: str, header_text: str | None = None) -> bool:
    from semantica_agent.modules.distillation.formula_syntax import (
        aggregate_operands,
        is_clean_preview_expression,
    )

    cells = _table_cells(row_text)
    if header_text is None:
        return False
    headers = _table_cells(header_text)
    if not cells or len(headers) != len(cells):
        return False
    numeric_columns = _distribution_columns(headers)
    preview_columns = {col for col, h in enumerate(headers) if _PREVIEW_HEADER.fullmatch(h.strip())}
    id_columns = {col for col, h in enumerate(headers) if _ID_HEADER.fullmatch(h.strip())}
    link = re.compile(r"\[[^\]\n]+\]\((?!//)[^\s()?#:\\]+\.md\)")
    technical = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*$")
    identifier = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{1,63}$")
    inline_scalar = re.compile(r"^`[^`\s=<>≤≥≠+*/(),]+`$")
    for column, value in enumerate(cells):
        stripped = value.strip()
        if not stripped or stripped in {"—", "-"}:
            continue
        if link.fullmatch(stripped):
            label = (
                re.sub(r"\]\((?!//)[^\s()?#:\\]+\.md\)$", "]", stripped)
                .removeprefix("[")
                .removesuffix("]")
            )
            if narrative_restricted(label, statement_type="skip", _check_table=False):
                return False
            continue
        inner = stripped.strip("`").strip()
        if column in preview_columns:
            if re.fullmatch(r"WHERE(?:\([^)]*\))?", headers[column], re.I):
                if not _is_clean_where_preview(inner):
                    return False
                continue
            if re.fullmatch(
                r"表达式|公式|计算式|计算表达式|expression|formula", headers[column], re.I
            ):
                if is_clean_preview_expression(inner):
                    continue
            elif aggregate_operands(inner):
                continue
            if inner.endswith(("...", "…")) and _SQL_PREVIEW_START.match(inner):
                continue
        if (
            column in id_columns
            and identifier.fullmatch(inner)
            and not _ASCII_QUALIFIERS.search(inner)
        ):
            continue
        if inline_scalar.fullmatch(stripped) and not narrative_restricted(
            inner, statement_type="skip", _check_table=False
        ):
            continue
        if column in numeric_columns and _NUMERIC_CELL.fullmatch(inner):
            continue
        if "," in stripped and all(
            technical.fullmatch(part.strip())
            and not _ASCII_QUALIFIERS.search(part.strip())
            and not re.search(r"\d", part.strip())
            for part in stripped.split(",")
        ):
            continue
        if narrative_restricted(value, statement_type="skip", _check_table=False):
            return False
    return True


_PROVENANCE_HEADING = re.compile(
    r"^(#{1,6})\s*(?:来源与置信度|来源说明|来源|元数据|文档信息|置信度|metadata|provenance|sources?)\s*$",
    re.I,
)
_PROVENANCE_TIMESTAMP = re.compile(
    r"^(?:[-*]\s+)?(?:生成时间|导出时间|generated[ _]at|exported[ _]at)\s*[:：]\s*"
    r"\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)?$",
    re.I,
)
_PROVENANCE_ORIGIN = re.compile(
    r"^[-*]\s+(?:`?auto`?|自动解析|解析方式|生成方式|来源|置信度)\s*(?:—|--|-|[:：])\s*"
    r"(?:自动解析自|auto[- ]?parsed from|解析自)\s+[A-Za-z0-9_.\s/-]{1,80}$",
    re.I,
)
_PROVENANCE_DISCLAIMER = re.compile(r"^[-*]\s+表达式归一化可能丢失(?:边界|特殊)情况[。.]?$")
_PROVENANCE_KV = re.compile(
    r"^[-*]\s+(?:来源|置信度|命名来源|生成方式|解析方式|来源看板|文档版本|版本|指纹|"
    r"维护人|负责人|作者|variant_?id|fingerprint|confidence|source|owner|author)\s*[:：]\s*"
    r"[^，,；;。！？!?\n]{1,80}$",
    re.I,
)


def _is_provenance_line(text: str) -> bool:
    normalized = unicodedata.normalize("NFKC", text).strip()
    return bool(
        _PROVENANCE_TIMESTAMP.fullmatch(normalized)
        or _PROVENANCE_ORIGIN.fullmatch(normalized)
        or _PROVENANCE_DISCLAIMER.fullmatch(normalized)
        or (
            _PROVENANCE_KV.fullmatch(normalized)
            and not narrative_restricted(normalized, statement_type="skip", _check_table=False)
        )
    )


def provenance_section_lines(lines: list[dict]) -> set[int]:
    result: set[int] = set()
    fence = None
    headings = []
    provenance_headings = []
    for index, row in enumerate(lines):
        text = unicodedata.normalize("NFKC", row["text"]).strip()
        if text.startswith(("```", "~~~")):
            fence = None if fence and text.startswith(fence) else (text[:3] if not fence else fence)
            continue
        if fence:
            continue
        heading = re.match(r"^(#{1,6})\s+", text)
        if heading:
            level = len(heading.group(1))
            headings.append((index, level))
            if _PROVENANCE_HEADING.fullmatch(text):
                provenance_headings.append((index, level))
    for index, level in provenance_headings:
        end = len(lines)
        for next_index, next_level in headings:
            if next_index > index and next_level <= level:
                end = next_index
                break
        body = []
        for row_index in range(index + 1, end):
            text = unicodedata.normalize("NFKC", lines[row_index]["text"]).strip()
            if text:
                body.append((row_index, text))
        if body and all(_is_provenance_line(text) for _, text in body):
            result.update(lines[row_index].get("line_no", row_index + 1) for row_index, _ in body)
    return result


def is_verified_provenance_text(text: str) -> bool:
    rows = [line for line in text.splitlines() if unicodedata.normalize("NFKC", line).strip()]
    return bool(rows) and all(_is_provenance_line(line) for line in rows)


def is_verified_provenance_span(lines: list[dict], start_line: int, end_line: int) -> bool:
    if not (1 <= start_line <= end_line <= len(lines)):
        return False
    nonempty = [
        index for index in range(start_line, end_line + 1) if lines[index - 1]["text"].strip()
    ]
    if not nonempty:
        return False
    verified = provenance_section_lines(lines)
    return all(index in verified for index in nonempty)


def table_header_for_row(lines: list[dict], line_no: int) -> str | None:
    index = line_no - 1
    if index < 2 or index >= len(lines) or "|" not in lines[index]["text"]:
        return None
    cursor = index - 1
    while (
        cursor >= 1
        and "|" in lines[cursor]["text"]
        and not _MD_TABLE_SEP_RE.match(lines[cursor]["text"])
    ):
        cursor -= 1
    if (
        cursor >= 1
        and _MD_TABLE_SEP_RE.match(lines[cursor]["text"])
        and "|" in lines[cursor - 1]["text"]
    ):
        return lines[cursor - 1]["text"]
    return None


def table_cells(text: str, *, strict: bool = False) -> list[str]:
    """Split a Markdown row, preserving escapes and inline code verbatim."""
    raw = text.strip()
    if strict and ("\n" in raw or "\r" in raw):
        return []
    framed_start = raw.startswith("|")
    if framed_start:
        raw = raw[1:]
    cells: list[str] = []
    buf: list[str] = []
    escaped = False
    code_ticks = 0
    i = 0
    while i < len(raw):
        ch = raw[i]
        if escaped:
            buf.append(ch)
            escaped = False
            i += 1
            continue
        if ch == "\\" and code_ticks == 0:
            if i + 1 < len(raw) and raw[i + 1] == "|":
                buf.append("\\|")
                i += 2
                continue
            buf.append(ch)
            escaped = True
            i += 1
            continue
        if ch == "`":
            run = 1
            while i + run < len(raw) and raw[i + run] == "`":
                run += 1
            if code_ticks == 0:
                code_ticks = run
            elif code_ticks == run:
                code_ticks = 0
            buf.append("`" * run)
            i += run
            continue
        if ch == "|" and code_ticks == 0:
            cells.append("".join(buf).strip())
            if i == len(raw) - 1:
                return [] if strict and not framed_start else cells
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    if strict and (code_ticks or escaped or framed_start):
        return []
    cells.append("".join(buf).strip())
    return cells


_table_cells = table_cells


_MD_TABLE_SEP_RE = re.compile(r"^\s*\|?(?:\s*:?-{3,}:?\s*\|)+\s*:?-{0,}:?\s*$")
_DIST_UNIT_SUFFIX = re.compile(r"\s*[（(](?:%|％|pct|次|条|笔|个)[）)]$", re.I)
_DISTRIBUTION_HEADER = re.compile(
    r"^(?:查询|出现|使用|历史|样本|统计|观测|命中)?(?:频次|次数|占比|比例|分布|样本数|频率)"
    r"(?:\s*[（(](?:%|％|pct|次|条|笔|个)[）)])?$"
    r"|^(?:observed[ _-]?|sample[ _-]?|query[ _-]?)?"
    r"(?:frequency|freq|count|counts|ratio|share|pct|percentage|distribution|occurrences)"
    r"(?:\s*[（(](?:%|％|pct)[）)])?$",
    re.I,
)
_RULE_HEADER = re.compile(
    r"(?:规则|条件|约束|口径|定义|说明|要求|逻辑|公式|默认|折扣|最低|最高|上限|下限|阈值|"
    r"\b(?:rule|rules|condition|conditions|constraint|definition|requirement|policy|formula|"
    r"default|discount|min|max|limit|threshold)\b)",
    re.I,
)
_NUMERIC_CELL = re.compile(
    r"^(?:[约~≈]\s*)?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?:\s*(?:%|％|次|条|笔|个))?$"
)


_SAMPLE_DATE_HEADER = re.compile(
    r"^(?:最近使用|最后使用|采样时间|统计时间|样本日期|最近查询|更新日期|"
    r"last[ _-]?used|sample[ _-]?date|observed[ _-]?at)(?:时间|日期)?$",
    re.I,
)
_ISO_DATE_CELL = re.compile(r"^\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}(?::\d{2})?)?$")


def _distribution_columns(headers):
    return {
        column
        for column, header in enumerate(headers)
        if _DISTRIBUTION_HEADER.fullmatch(header.strip()) and not _RULE_HEADER.search(header)
    }


def _observed_distribution_tables(lines: list[dict]) -> list[dict]:
    tables = []
    fence = None
    index = 0
    while index + 2 < len(lines):
        text = lines[index]["text"].strip()
        if text.startswith(("```", "~~~")):
            if fence is None:
                fence = text[:3]
            elif text.startswith(fence):
                fence = None
            index += 1
            continue
        if fence or "|" not in text or not _MD_TABLE_SEP_RE.match(lines[index + 1]["text"]):
            index += 1
            continue
        headers = _table_cells(text)
        separator = _table_cells(lines[index + 1]["text"])
        if not headers or len(headers) != len(separator):
            index += 1
            continue
        numeric_columns = _distribution_columns(headers)
        if not numeric_columns:
            index += 1
            continue
        end, numeric, malformed = index + 2, False, False
        while end < len(lines):
            row = lines[end]["text"].strip()
            if not row or "|" not in row or _MD_TABLE_SEP_RE.match(row):
                break
            cells = _table_cells(row)
            if len(cells) != len(headers):
                malformed = True
                end += 1
                continue
            if any(
                column < len(cells) and _NUMERIC_CELL.fullmatch(cells[column].strip("`").strip())
                for column in numeric_columns
            ):
                numeric = True
            end += 1
        if end > index + 2 and numeric and not malformed:
            tables.append(
                {
                    "start_line": lines[index].get("line_no", index + 1),
                    "end_line": lines[end - 1].get("line_no", end),
                }
            )
        index = max(index + 1, end)
    return tables


_THRESHOLDS = re.compile(r"([<>]=?|[≤≥≠]|!=|==)\s*([+-]?(?:\d+(?:\.\d+)?|\.\d+)%?)")
QUALIFIERS = re.compile(
    r"不(?!同(?:日期|时间|阶段|地点|部门|场景|系统|渠道))(?:计入|含|包括|适用|得|能|再|纳入|允许|参与|计算|超过|低于|高于|是|予)?|"
    r"非(?:测试单|会员|订单)?|无需|排除|除外|禁止|仅限|否|勿|无|未|除|禁|仅|只|但|限|例外|特殊|豁免|"
    r"必须|若|条件|否则|另有|有效|生效|失效|废止|适用|截至|截止|开始|起算|起执行|起实施|自[^。；\n]{1,32}起|"
    r"期间|临时|暂|试行|扣减|纳入|大于|小于|等于|计入|方可|至多|至少|高于|低于|超过|须|免单|"
    r"即日起|日起|周起|月起|季起|季度起|年起|起(?:按|执行|实施|生效|实行|适用|计|算|停|止|改|切换)|"
    r"一旦|倘若|如果|除非|应当|方能|当[^。；\n]{1,64}时|严禁|始终|直到|"
    r"以内|以上|以下|满足|满|每|\d{4}[-年/]\d{1,2}(?:[-月/]\d{1,2})?|"
    r"\b(?:no|not|cannot|never|except\w*|exclud\w*|unless|without|only|if|but|until|before|after|"
    r"since|effective|valid|must|per|subject to)\b|n't\b",
    re.I,
)
CAVEAT = re.compile(
    QUALIFIERS.pattern
    + r"|其他|其它|草案|历史|讨论|变更|更新|定义|公式|口径|枚举|边界|[0-9%％=<>≤≥≠]|"
    r"\b(?:enum|boundary|temporal|discussion|filter|draft|definition|formula)\b",
    re.I,
)
CITATION = re.compile(
    r"见|参照|参考|依据|按照|同上|同下|如上|如下|引用|附表|附件|详述|第.{1,16}[条节章]|《|https?://|\]\(|\b(?:see|refer\w*)\b",
    re.I,
)


def statement_type(item):
    # Pre-contract S04 receipts used the localized definition label.
    value = item.get("statement_type")
    if value is None:
        return ""
    value = str(value).strip()
    return "definition" if value == "定义" else value


_SUBJECT_CELL_PUNCT = re.compile(r"[，,。；;：:！？!?]")
_COMPOUND_SUBJECT_QUALIFIERS = frozenset({"有效", "valid"})
_TEMPORAL_VALID_SUBJECT = re.compile(
    r"有效(?:期|范围|时间|日)|\bvalid\s*(?:period|range|until|from|date)\b", re.I
)


def _unwrap_cell_label(cell: str) -> str:
    text = unicodedata.normalize("NFKC", cell).strip()
    for marker in ("**", "__", "`"):
        if len(text) > 2 * len(marker) and text.startswith(marker) and text.endswith(marker):
            inner = text[len(marker) : -len(marker)].strip()
            if marker not in inner:
                return inner
    return text


def _strip_subject_cell(original: str, term: str | None) -> str:
    """Exclude an exact compound subject cell label already preserved in normalized_term."""
    if not term or "\n" in original.strip():
        return original
    cells = _table_cells(original, strict=True)
    if len(cells) < 2:
        return original
    first = _unwrap_cell_label(cells[0])
    cleaned = _unwrap_cell_label(term)
    if (
        not cleaned
        or first.casefold() != cleaned.casefold()
        or _COMPARE_OP.search(first)
        or _THRESHOLDS.search(first)
        or _SUBJECT_CELL_PUNCT.search(first)
        or _TEMPORAL_VALID_SUBJECT.search(first)
    ):
        return original
    found = QUALIFIERS.findall(first)
    if (
        not found
        or not all(q.casefold() in _COMPOUND_SUBJECT_QUALIFIERS for q in found)
        or not re.sub(r"(?i)有效|\bvalid\b|\s+", "", first)
    ):
        return original
    return " | ".join(cells[1:])


_SPECIAL_METRIC = r"特殊[\u4e00-\u9fffA-Za-z_]{2,32}"
_SPECIAL_RULE = re.compile(
    r"情况|情形|处理|例外|除外|限制|规则|条件|说明|要求|约束|场景|情境|时期|期间|范围|适用|豁免|计算方式|计算方法|口径|政策|规定|操作"
)


def is_clean_special_metric_title(value: str) -> bool:
    title = value.strip()
    return bool(
        re.fullmatch(_SPECIAL_METRIC, title)
        and not _SPECIAL_RULE.search(title[2:])
        and QUALIFIERS.findall(title) == ["特殊"]
        and not _ASCII_QUALIFIERS.search(title)
        and not narrative_restricted(title[2:], statement_type="skip", _check_table=False)
    )


def _wave4_special_titles(lines: list[dict]) -> frozenset[str]:
    headings = set()
    fence = None
    for row in lines:
        text = row["text"]
        if fence:
            if re.fullmatch(rf"[ \t]*{fence[0]}{{{len(fence)},}}[ \t]*", text):
                fence = None
            continue
        opening = re.match(r"[ \t]*(`{3,}|~{3,})", text)
        if opening:
            fence = opening[1]
            continue
        heading = re.fullmatch(rf"#[ \t]+(?:指标[：:][ \t]*)?({_SPECIAL_METRIC})[ \t]*", text)
        if heading:
            headings.add(heading[1])
        elif re.match(r"#[ \t]+\S", text):
            return frozenset()
    if len(headings) != 1 or not is_clean_special_metric_title(next(iter(headings))):
        return frozenset()
    return frozenset(headings)


def is_clean_metric_title(value: str) -> bool:
    if not isinstance(value, str) or not (
        match := re.fullmatch(r"([\u4e00-\u9fffA-Za-z_]{1,64})(?:\(暂\)|（暂）)?", value)
    ):
        return False
    base = match[1]
    if _SPECIAL_RULE.search(base) or re.search(
        r"有效(?:期|范围|时|日|状态|成立|至|到|结束|终止|截止|开始|起|天|周|月|季|年|截|区间|内|前|后|性)|"
        r"查询时|请使用|需要|应该|可以|用于|如何|通过|按照|备注|保留|默认",
        base,
    ):
        return False
    if base.startswith("特殊"):
        return is_clean_special_metric_title(base)
    if re.match(r"非(?:[A-Za-z]|标)", base):
        base = base[1:]
    elif base.startswith("有效"):
        base = base[2:]
    elif re.fullmatch(r".+有效.*(?:利润|净额|金额|收入|成本|数量|订单额|订单量|比率|率)", base):
        base = base.replace("有效", "", 1)
    return bool(
        base
        and not QUALIFIERS.search(base)
        and not _ASCII_QUALIFIERS.search(base)
        and not narrative_restricted(base, statement_type="skip", _check_table=False)
    )


def unfenced_rows(lines: list[dict]):
    fence = None
    for n, row in enumerate(lines, 1):
        text = row["text"]
        if fence:
            if re.fullmatch(rf"[ \t]*{fence[0]}{{{len(fence)},}}[ \t]*", text):
                fence = None
        elif opening := re.match(r"[ \t]*(`{3,}|~{3,})", text):
            fence = opening[1]
        elif row.get("start_offset") is None and row.get("end_offset") is None:
            yield row.get("line_no", n), row


VARIANT_TITLE = re.compile(r"\x23 口径变体：([^`|\r\n]{1,67})")
VARIANT_METRIC = re.compile(r"- (业务指标名|指标组): `([^`|\r\n]{1,67})`")


def corroborated_metric_titles(lines: list[dict]) -> frozenset[str]:
    headings, names = set(), set()
    for _, row in unfenced_rows(lines):
        text = row["text"]
        if text.splitlines() != [text] and text:
            return frozenset()
        if re.match(r" {0,3}\x23(?:[ \t]|$)", text):
            heading = re.fullmatch(r" {0,3}\x23[ \t]+(?:指标[：:][ \t]*|口径变体：)?(.+?)\s*", text)
            if not heading or not is_clean_metric_title(heading[1]):
                return frozenset()
            headings.add(heading[1])
        elif re.match(r"\s*[-*]\s+业务指标名\s*[:：]", text):
            name = VARIANT_METRIC.fullmatch(text)
            if not name:
                return frozenset()
            names.add(name[2])
    return frozenset(headings) if len(headings) == 1 and names <= headings else frozenset()


def variant_header_titles(lines: list[dict], titles: frozenset[str]) -> dict[int, str]:
    header = {}
    title = None
    for number, row in unfenced_rows(lines):
        text = row["text"]
        if re.match(r" {0,3}\x23{2}(?:[ \t]|$)", text):
            break
        if heading := VARIANT_TITLE.fullmatch(text):
            title = heading[1] if heading[1] in titles else None
        if title:
            header[number] = title
    return header


_corroborated_special_titles = corroborated_metric_titles


def is_metric_title_scope(scope: str, *, source_titles: frozenset[str]) -> bool:
    return len(source_titles) == 1 and scope in source_titles and is_clean_metric_title(scope)


def _masked_subject(text: str, source_title: str, *, historical: bool) -> str:
    valid = is_clean_special_metric_title if historical else is_clean_metric_title
    if (
        not valid(source_title)
        or re.search(r"[\r\n]", text)
        or (not historical and text.splitlines() != [text])
    ):
        return text
    cells = table_cells(text, strict=True)
    if (
        len(cells) != 2
        or "`" in cells[1]
        or not re.search(r"(?<![!\\])\[[^\]\r\n]+\]\((?!//)[^\s()?#:\\]+\.md\)", cells[1])
    ):
        return text
    match = re.fullmatch(
        rf"{re.escape(source_title)}(占[\u4e00-\u9fffA-Za-z_]{{1,24}}多少[？?]?)?", cells[0]
    )
    if not match or (
        match[1] and narrative_restricted(match[1], statement_type="reference", _check_table=False)
    ):
        return text
    return text.replace(source_title, source_title[2:] if historical else "metric_subject", 1)


def mask_metric_subject(text: str, *, source_title: str) -> str:
    return _masked_subject(text, source_title, historical=False)


mask_special_metric_subject = mask_metric_subject


def two_column_headers(lines: list[dict]) -> dict[int, str]:
    headers = {}
    previous = header = None
    last = 0
    for n, row in unfenced_rows(lines):
        text = row["text"]
        if last + 1 != n or "|" not in text:
            previous = header = None
        if _MD_TABLE_SEP_RE.fullmatch(text):
            cells = table_cells(text, strict=True)
            header = (
                previous
                if len(cells) == 2 and all(re.fullmatch(r":?-{3,}:?", cell) for cell in cells)
                else None
            )
        elif header:
            headers[n] = header
        previous, last = text, n
    return headers


def is_anti_pattern_row(row_text: str, header_text: str | None) -> bool:
    if not header_text or re.search(r"[\r\n\u2028\u2029]", row_text + header_text):
        return False
    cells = table_cells(row_text, strict=True)
    return (
        tuple(table_cells(header_text, strict=True)) == ("错误做法", "正确做法")
        and len(cells) == 2
        and all(cells)
    )


_EXPLORATORY_FILTER_HEADERS = {
    ("条件", "说明"),
    ("条件", "类型"),
    ("筛选条件", "说明"),
    ("筛选条件", "类型"),
    ("condition", "note"),
    ("condition", "description"),
    ("condition", "type"),
    ("filter", "type"),
    ("filter", "note"),
    ("condition", "kind"),
    ("filter", "kind"),
}
_EXPLORATORY_FILTER_LABELS = frozenset(
    {"时间筛选(值仅示例)", "业务筛选(不固定)", "业务默认筛选(≥90%固定)"}
)
_SQL_PREDICATE_OPERATOR = re.compile(
    r"(?:=|!=|<>|<=|>=|<|>|\bIN\s*\(|\bLIKE\b|\bIS\s+(?:NOT\s+)?NULL\b)",
    re.I,
)
_SQL_PREDICATE_MARKER = re.compile(r";|--|/\*|\*/")
_SQL_FORBIDDEN_PREDICATE_KW = re.compile(
    r"\b(?:SELECT|UNION|FROM|JOIN|DROP|INSERT|UPDATE|DELETE|CREATE|ALTER|EXEC|EXECUTE|"
    r"INTO|HAVING|ORDER|GROUP|LIMIT|OFFSET|WITH|WHERE|WINDOW|QUALIFY|MERGE|GRANT|"
    r"REVOKE|TRUNCATE)\b",
    re.I,
)
_SQL_PREDICATE_ALLOWED_FUNC_NAMES = frozenset({"str_to_time", "date_trunc"})
_SQL_PREDICATE_ALLOWED_CAST_TYPES = frozenset({"date", "datetime", "timestamp"})
_SQL_FUNCTION_ARGS = re.compile(r"\b[A-Za-z_][A-Za-z0-9_]*\s*\([^()\r\n]*\)")
_SQL_PREDICATE_START = re.compile(r"^(?:NOT\s+)?(?:[A-Za-z_`(]|CASE\b)", re.I)


def _normalize_exploratory_cell(value: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", value).strip()).casefold()


def _mask_sql_function_literals(text: str) -> str:
    return _SQL_FUNCTION_ARGS.sub(lambda match: re.sub(_SQL_STRING_LIT, "''", match.group(0)), text)


def _balanced_sql_delimiters(text: str) -> bool:
    depth = 0
    in_quote = False
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if in_quote:
            if char == "\\" and index + 1 < length:
                index += 2
                continue
            if char == "'":
                if index + 1 < length and text[index + 1] == "'":
                    index += 2
                    continue
                in_quote = False
            index += 1
            continue
        if char == "'":
            in_quote = True
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth < 0:
                return False
        index += 1
    return not in_quote and depth == 0


_SQL_WHERE_PREFIX = "SELECT 1 WHERE "


def _validated_filter_ast(value: str, *, allow_root_case: bool = False):
    import sqlglot
    from sqlglot import exp

    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > 16_384
        or "\n" in value
        or "\r" in value
    ):
        return None
    stripped = value.strip()
    if (
        _SQL_PREDICATE_MARKER.search(stripped)
        or not _SQL_PREDICATE_OPERATOR.search(stripped)
        or not _SQL_PREDICATE_START.match(stripped)
        or not _balanced_sql_delimiters(stripped)
    ):
        return None
    masked = _mask_sql_function_literals(_mask_sql_predicate_literals(stripped))
    if _SQL_FORBIDDEN_PREDICATE_KW.search(masked) or any(ord(char) > 127 for char in masked):
        return None
    try:
        parsed = sqlglot.parse(_SQL_WHERE_PREFIX + stripped, read="mysql")
    except (sqlglot.errors.SqlglotError, RecursionError):
        return None
    if len(parsed) != 1 or not isinstance(parsed[0], exp.Select):
        return None
    where = parsed[0].args.get("where")
    if not isinstance(where, exp.Where) or where.this is None:
        return None
    if any(value for key, value in parsed[0].args.items() if key not in {"expressions", "where"}):
        return None
    root = where.this
    while isinstance(root, exp.Paren):
        root = root.this
    if not (allow_root_case and isinstance(root, exp.Case)) and not isinstance(
        root,
        (
            exp.EQ,
            exp.NEQ,
            exp.LT,
            exp.LTE,
            exp.GT,
            exp.GTE,
            exp.In,
            exp.Like,
            exp.ILike,
            exp.Is,
            exp.Not,
            exp.And,
            exp.Or,
            exp.Between,
        ),
    ):
        return None
    for node in parsed[0].walk():
        if node.comments or (
            node is not parsed[0]
            and isinstance(node, (exp.Subquery, exp.Query, exp.Command, exp.Window))
        ):
            return None
        if isinstance(node, exp.Cast):
            to_type = node.args.get("to")
            type_name = (
                to_type.this.name.casefold()
                if isinstance(to_type, exp.DataType) and to_type.this
                else ""
            )
            if type_name not in _SQL_PREDICATE_ALLOWED_CAST_TYPES:
                return None
            continue
        if isinstance(node, exp.Func):
            if isinstance(node, exp.Anonymous):
                if node.name.casefold() not in _SQL_PREDICATE_ALLOWED_FUNC_NAMES:
                    return None
            elif not isinstance(
                node,
                (
                    exp.And,
                    exp.Or,
                    exp.Case,
                    exp.If,
                    exp.StrToTime,
                    exp.TimestampTrunc,
                    exp.DateTrunc,
                ),
            ):
                return None
    return root


def _is_clean_sql_filter_predicate(value: str) -> bool:
    return _validated_filter_ast(value) is not None


def _literal_in_list(predicate: str):
    from sqlglot import exp

    def literal(node):
        return isinstance(node, exp.Literal) or (
            isinstance(node, exp.Neg) and isinstance(node.this, exp.Literal) and node.this.is_number
        )

    node = _validated_filter_ast(predicate, allow_root_case=True)
    if isinstance(node, (exp.EQ, exp.NEQ, exp.LT, exp.LTE, exp.GT, exp.GTE)):
        if not isinstance(node.this, exp.Case) or not literal(node.expression):
            return None
        node = node.this
    if isinstance(node, exp.Case):
        branches = node.args.get("ifs", [])
        default = node.args.get("default")
        if (
            node.this is not None
            or len(branches) != 1
            or not literal(branches[0].args.get("true"))
            or (default is not None and not literal(default))
        ):
            return None
        node = branches[0].this
    if isinstance(node, exp.Not):
        node = node.this
        if isinstance(node, exp.Not) and re.match(
            rf"\s*(?:CASE\s+WHEN\s+)?NOT\s+{_SQL_PRED_IDENT}\s+NOT\s+IN\s*\(", predicate, re.I
        ):
            node = node.this
    if (
        not isinstance(node, exp.In)
        or not isinstance(node.this, exp.Column)
        or len(node.expressions) < 4
        or not all(literal(item) for item in node.expressions)
    ):
        return None
    return node


def _wave4_exploratory_filter_abbreviation(predicate: str) -> str | None:
    if len(predicate) <= 500 or "..." in predicate or "…" in predicate:
        return None
    membership = _literal_in_list(predicate)
    if membership is None or not _SQL_LITERAL_IN.search(predicate):
        return None

    from sqlglot import exp

    def token_end(item):
        token = item.this if isinstance(item, exp.Neg) else item
        return token.meta.get("end")

    ends = [token_end(membership.expressions[index]) for index in (2, -1)]
    if None in ends:
        return None
    offset = len(predicate) - len(predicate.lstrip()) - len(_SQL_WHERE_PREFIX) + 1
    start, end = (pos + offset for pos in ends)
    if not predicate[start:].lstrip().startswith(",") or not predicate[end:].lstrip().startswith(
        ")"
    ):
        return None
    result = predicate[:start] + ", ..." + predicate[end:]
    return result if preserves_qualifiers(predicate, result) else None


def _membership_edits(predicate, root):
    """Walk only the closed CASE grammar, consuming the same tokens in the source."""
    from sqlglot import exp

    comparisons = (exp.EQ, exp.NEQ, exp.LT, exp.LTE, exp.GT, exp.GTE)
    comparison = r"(?:!=|<>|<=|>=|=|<|>)"
    base = len(predicate) - len(predicate.lstrip()) - len(_SQL_WHERE_PREFIX)
    cursor = 0
    edits = []

    def consume(pattern):
        nonlocal cursor
        match = re.compile(r"\s*" + pattern, re.I).match(predicate, cursor)
        if match:
            cursor = match.end()
        return bool(match)

    def literal(node):
        nonlocal cursor
        if isinstance(node, exp.Neg):
            node = node.this
            if not isinstance(node, exp.Literal) or not node.is_number or not consume("-"):
                return False
        if not isinstance(node, exp.Literal):
            return False
        start, end = node.meta.get("start"), node.meta.get("end")
        if type(start) is not int or type(end) is not int:
            return False
        start, end = start + base, end + base + 1
        if not cursor <= start < end <= len(predicate) or predicate[cursor:start].strip():
            return False
        token = predicate[start:end]
        if not re.fullmatch(
            _SQL_STRING_LIT if node.is_string else r"(?:\d+(?:\.\d*)?|\.\d+)(?:[Ee][+-]?\d+)?",
            token,
        ):
            return False
        cursor = end
        return True

    def test(node, *, membership_only=False):
        if consume(r"NOT\b"):
            if not isinstance(node, exp.Not):
                return False
            node = node.this
        if not consume(_SQL_PRED_IDENT):
            return False
        if isinstance(node, exp.Not):
            if isinstance(node.this, exp.In):
                if not consume(r"NOT\b"):
                    return False
            elif not isinstance(node.this, exp.Is):
                return False
            node = node.this
        if not isinstance(node.this, exp.Column):
            return False
        if isinstance(node, exp.In):
            if (
                not node.expressions
                or node.args.get("query")
                or node.args.get("unnest")
                or not consume(r"IN\s*\(")
            ):
                return False
            for index, item in enumerate(node.expressions):
                if (index and not consume(",")) or not literal(item):
                    return False
                if index == 2:
                    third = cursor
            if len(node.expressions) >= 4:
                edits.append((third, cursor))
            return consume(r"\)")
        if membership_only:
            return False
        if isinstance(node, exp.Like):
            return (
                consume(r"(?:NOT\s+)?LIKE\b")
                and isinstance(node.expression, exp.Literal)
                and node.expression.is_string
                and literal(node.expression)
            )
        if isinstance(node, exp.Is):
            return isinstance(node.expression, exp.Null) and consume(r"IS\s+(?:NOT\s+)?NULL\b")
        return isinstance(node, comparisons) and consume(comparison) and literal(node.expression)

    compared = isinstance(root, comparisons)
    case = root.this if compared else root
    if isinstance(case, exp.Case):
        branches = case.args.get("ifs", [])
        if (
            case.this is not None
            or not branches
            or (not compared and len(branches) != 1)
            or not consume(r"CASE\b")
        ):
            return []
        for branch in branches:
            if not (
                isinstance(branch, exp.If)
                and consume(r"WHEN\b")
                and test(branch.this)
                and consume(r"THEN\b")
                and literal(branch.args.get("true"))
            ):
                return []
        default = case.args.get("default")
        if default is not None and not (consume(r"ELSE\b") and literal(default)):
            return []
        if not consume(r"END\b") or (
            compared and not (consume(comparison) and literal(root.expression))
        ):
            return []
    elif compared or not test(root, membership_only=True):
        return []
    return edits if not predicate[cursor:].strip() else []


def exploratory_filter_abbreviation(predicate: str) -> str | None:
    if not isinstance(predicate, str) or "..." in predicate or "…" in predicate:
        return None
    root = _validated_filter_ast(predicate, allow_root_case=True)
    if root is None or not (edits := _membership_edits(predicate, root)):
        return None
    result = predicate
    for start, end in reversed(edits):
        result = result[:start] + ", ..." + result[end:]
    return result if preserves_qualifiers(predicate, result) else None


def exploratory_row_abbreviation(predicate: str, type_label: str) -> str | None:
    return exploratory_filter_abbreviation(predicate) if type_label == "业务筛选(不固定)" else None


def exploratory_filter_table_row(row_text: str, header_text: str | None) -> tuple[str, str] | None:
    if (
        not isinstance(row_text, str)
        or not isinstance(header_text, str)
        or "\n" in row_text
        or "\r" in row_text
        or "\n" in header_text
        or "\r" in header_text
    ):
        return None
    headers = table_cells(header_text, strict=True)
    cells = table_cells(row_text, strict=True)
    if len(headers) != 2 or len(cells) != 2:
        return None
    normalized_headers = tuple(_normalize_exploratory_cell(header) for header in headers)
    if normalized_headers not in {
        tuple(_normalize_exploratory_cell(header) for header in pair)
        for pair in _EXPLORATORY_FILTER_HEADERS
    }:
        return None
    predicate, label = cells
    normalized_label = unicodedata.normalize("NFKC", label).strip()
    normalized_label = re.sub(r"\s+", "", normalized_label)
    if normalized_label not in _EXPLORATORY_FILTER_LABELS:
        return None
    if (
        not _is_observed_sql_predicate(predicate)
        and _validated_filter_ast(predicate, allow_root_case=True) is None
    ):
        return None
    return predicate, normalized_label


_WAVE3_EXPLORATORY_FILTER_LABELS = frozenset({"时间筛选(值仅示例)", "业务筛选(不固定)"})


def _wave3_is_clean_sql_filter_predicate(value: str) -> bool:
    import sqlglot
    from sqlglot import exp

    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > 16_384
        or "\n" in value
        or "\r" in value
    ):
        return False
    stripped = value.strip()
    if (
        _SQL_PREDICATE_MARKER.search(stripped)
        or not _SQL_PREDICATE_OPERATOR.search(stripped)
        or not _SQL_PREDICATE_START.match(stripped)
        or not _balanced_sql_delimiters(stripped)
    ):
        return False
    masked = _mask_sql_function_literals(_mask_sql_predicate_literals(stripped))
    if _SQL_FORBIDDEN_PREDICATE_KW.search(masked) or any(ord(char) > 127 for char in masked):
        return False
    try:
        parsed = sqlglot.parse(f"SELECT 1 WHERE {stripped}", read="mysql")
    except sqlglot.errors.ParseError:
        return False
    if len(parsed) != 1 or not isinstance(parsed[0], exp.Select):
        return False
    where = parsed[0].args.get("where")
    if not isinstance(where, exp.Where) or where.this is None:
        return False
    if any(
        parsed[0].args.get(clause)
        for clause in ("from_", "joins", "group", "having", "order", "limit", "offset", "with_")
    ):
        return False
    root = where.this
    while isinstance(root, exp.Paren):
        root = root.this
    if not isinstance(
        root,
        (
            exp.EQ,
            exp.NEQ,
            exp.LT,
            exp.LTE,
            exp.GT,
            exp.GTE,
            exp.In,
            exp.Like,
            exp.ILike,
            exp.Is,
            exp.Not,
            exp.And,
            exp.Or,
            exp.Between,
        ),
    ):
        return False
    for node in where.this.walk():
        if isinstance(node, (exp.Subquery, exp.Query, exp.Command, exp.Window)):
            return False
        if isinstance(node, exp.Cast):
            to_type = node.args.get("to")
            type_name = (
                to_type.this.name.casefold()
                if isinstance(to_type, exp.DataType) and to_type.this
                else ""
            )
            if type_name not in _SQL_PREDICATE_ALLOWED_CAST_TYPES:
                return False
            continue
        if isinstance(node, exp.Func):
            if isinstance(node, exp.Anonymous):
                if node.name.casefold() not in _SQL_PREDICATE_ALLOWED_FUNC_NAMES:
                    return False
            elif not isinstance(
                node, (exp.Case, exp.If, exp.StrToTime, exp.TimestampTrunc, exp.DateTrunc)
            ):
                return False
    return True


def wave3_exploratory_filter_table_row(
    row_text: str, header_text: str | None
) -> tuple[str, str] | None:
    if (
        not isinstance(row_text, str)
        or not isinstance(header_text, str)
        or "\n" in row_text
        or "\r" in row_text
        or "\n" in header_text
        or "\r" in header_text
    ):
        return None
    headers = table_cells(header_text, strict=True)
    cells = table_cells(row_text, strict=True)
    if len(headers) != 2 or len(cells) != 2:
        return None
    normalized_headers = tuple(_normalize_exploratory_cell(header) for header in headers)
    if normalized_headers not in {
        tuple(_normalize_exploratory_cell(header) for header in pair)
        for pair in _EXPLORATORY_FILTER_HEADERS
    }:
        return None
    predicate, label = cells
    normalized_label = re.sub(r"\s+", "", unicodedata.normalize("NFKC", label).strip())
    if normalized_label not in _WAVE3_EXPLORATORY_FILTER_LABELS:
        return None
    if not _is_observed_sql_predicate(predicate) and not _wave3_is_clean_sql_filter_predicate(
        predicate
    ):
        return None
    return predicate, normalized_label


_SQL_PRED_IDENT = r"(?:`[A-Za-z_][A-Za-z0-9_.]*`|\b[A-Za-z_][A-Za-z0-9_.]*)"
_SQL_STRING_LIT = r"(?:[eEnN])?'(?:''|\\[^\r\n]|[^'\\\r\n])*'"
_SQL_LITERAL_IN = re.compile(
    rf"{_SQL_PRED_IDENT}\s+(?:NOT\s+)?IN\s*\(\s*"
    rf"(?:(?:{_SQL_STRING_LIT}|-?\d+(?:\.\d+)?)\s*"
    rf"(?:,\s*(?:{_SQL_STRING_LIT}|-?\d+(?:\.\d+)?)\s*)*)\)",
    re.I,
)
_SQL_LITERAL_COMPARE = re.compile(
    rf"{_SQL_PRED_IDENT}\s*(?:!=|<>|<=|>=|=|<|>)\s*{_SQL_STRING_LIT}",
    re.I,
)
_SQL_LITERAL_LIKE = re.compile(
    rf"{_SQL_PRED_IDENT}\s+(?:NOT\s+)?LIKE\s+{_SQL_STRING_LIT}",
    re.I,
)


def _mask_sql_predicate_literals(text: str) -> str:
    for pattern in (_SQL_LITERAL_IN, _SQL_LITERAL_COMPARE, _SQL_LITERAL_LIKE):
        text = pattern.sub(
            lambda match: re.sub(_SQL_STRING_LIT, "''", match.group(0)),
            text,
        )
    return text


def preserves_qualifiers(original, summary, *, term: str | None = None):
    source = _mask_sql_predicate_literals(_strip_subject_cell(original, term))
    folded = summary.casefold()
    return all(signal.casefold() in folded for signal in QUALIFIERS.findall(source)) and set(
        _THRESHOLDS.findall(source)
    ).issubset(_THRESHOLDS.findall(summary))


def restricted(text, *, reference=False, process=False):
    text = unicodedata.normalize("NFKC", text).strip()
    if process:
        text = re.sub(r"^\s*\d+[.)、]\s+", "", text, flags=re.M)
    return not text or bool(CAVEAT.search(text)) or (not reference and bool(CITATION.search(text)))


def observed_distribution_tables(lines: list[dict]) -> list[dict]:
    return _observed_distribution_tables(lines)


def statement_key(item):
    return (
        str(item.get("start_line")),
        str(item.get("end_line")),
        item["normalized_term"].strip(),
        str(item.get("section_id")),
        str(item.get("start_offset")),
        str(item.get("end_offset")),
        " ".join(item["summary_claim"].split()),
        str(item.get("business_domain") or "").strip(),
        str(item.get("applicable_scope") or "").strip(),
        str(item.get("effective_from") or "").strip(),
        str(item.get("effective_to") or "").strip(),
    )
