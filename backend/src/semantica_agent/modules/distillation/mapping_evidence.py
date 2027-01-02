"""Join frozen A evidence to explicit declarations and bounded, review-only B candidates."""

import re
from collections import defaultdict
from copy import deepcopy
from datetime import date
from functools import cached_property

from semantica_agent.modules.documents.semantic_extraction import (
    _DEFINITION_KEYS as _EXTRACTION_KEYS,
)
from semantica_agent.modules.documents.semantic_extraction import (
    _ISO_DATE,
    MAPPING_FIELDS,
    _cell_content,
    _fold,
    _is_delimiter_cells,
    _matches_mapping,
    _unquote_identifier,
)
from semantica_agent.modules.documents.statements import table_cells

from .feedback import digest
from .sql_variant_admission import (
    _IDENTIFIER,
    _columns_from_node,
    _normalize_grain_candidates,
    _parse_single_sql,
    _qualifier_matches,
    _table_parts,
    _validate_filter_ast,
)

_DECLARATIONS = (*MAPPING_FIELDS, "proposed_columns", "proposed_role_alias", "role_alias")


def _term(value):
    return _fold(str(value or "")).strip()


_BINDING_TYPES = {"definition", "concept", "dimension", "enum", "enumeration"}


_DEFINITION_KEYS = {
    "名称": "name",
    "指标名称": "name",
    "概念名称": "name",
    "数据表": "table",
    "来源表": "table",
    "物理字段": "column",
    "指标字段": "column",
    "字段": "column",
}


_ROLE = re.compile(
    r"下单人|支付人|购买人|收款人|承运人|经办人|角色|(?<![a-z0-9_])role(?:_alias)?(?![a-z0-9_])",
    re.I,
)
_FILTER = re.compile(r"筛选|过滤|仅限|(?<![a-z0-9_])(?:where|filter_predicate)(?![a-z0-9_])", re.I)
_EXPRESSION = re.compile(
    r'[+*/=×÷−<>≤≥≠]|%(?=\s*\S)|[\w)"\']\s*-\s*[\w(."\']|'
    r"公式|操作数|引用|例外|\b(?:sum|avg|min|max|count)\s*\("
)


def binding_expression(text):
    return bool(_EXPRESSION.search(_fold(text).replace("`", "")))


_UNSAFE_METADATA = re.compile(
    r"表达式|计算|算法|条件|排除|或|减去|加上|乘以|除以|除外|二选一|任选其一|"
    r"(?<![a-z0-9_])(?:and|in|or|between|like|is\s+(?:not\s+)?null|exclude|formula|expression|"
    r"calculation|algorithm|filter|condition)(?![a-z0-9_])|"
    r"(?<![a-z0-9_])[a-z_][a-z0-9_]*\s*\(|"
    r"[a-z0-9_]\s*(?:[,;、|]|和|及|与)\s*[a-z_]"
)
_AGGREGATE = re.compile(r"(?:sum|avg|min|max|count)\s*\(\s*([a-z_][a-z0-9_]*)\s*\)", re.I)


def unsafe_definition_value(text):
    folded = _fold(text).replace("`", "").replace(r"\|", "|")
    return bool(
        _EXPRESSION.search(folded)
        or _UNSAFE_METADATA.search(folded)
        or _ROLE.search(folded)
        or _FILTER.search(folded)
    )


def _definition_key(cell):
    return _fold(cell).strip(" \t*_`:")


def definition_row_role(line):
    cells = table_cells(line, strict=True)
    if len(cells) != 2:
        return None
    key = _definition_key(cells[0])
    return _DEFINITION_KEYS.get(key) or next(
        (role for role, pattern in _EXTRACTION_KEYS.items() if pattern.fullmatch(key)),
        None,
    )


def definition_name_row(line):
    return definition_row_role(line) == "name"


def _table_lines(full_lines, indexes, section_id):
    for index in indexes:
        row = full_lines[index]
        if isinstance(row, dict):
            if row.get("section_id", section_id) != section_id:
                break
            if row.get("line_no", index + 1) != index + 1:
                raise ValueError("定义映射行号不一致")
            row = row.get("text")
        if not isinstance(row, str):
            raise ValueError("定义映射原文无效")
        if "|" not in row:
            break
        yield row


def definition_rows(text, *, full_lines=None, end_line=None, section_id=None):
    """Require all three roles in the citation and check the entire table for conflicts."""
    if (full_lines is None) != (end_line is None) or (
        end_line is not None and type(end_line) is not int
    ):
        raise ValueError("定义映射缺少原文或有效行号")
    lines = text.splitlines()
    rows = [table_cells(line, strict=True) for line in lines]
    roles = {_DEFINITION_KEYS.get(_definition_key(row[0])) for row in rows if row} - {None}
    if len(roles) < 2:
        return None
    if len(roles) != 3:
        raise ValueError("定义映射行不完整或有歧义")
    if full_lines is not None and end_line is not None:
        start = end_line - len(rows)
        if not 0 <= start < end_line <= len(full_lines):
            raise ValueError("定义映射超出原文范围")
        if list(_table_lines(full_lines, range(start, end_line), section_id)) != lines:
            raise ValueError("定义映射与冻结原文不一致")
        before = list(_table_lines(full_lines, range(start - 1, -1, -1), section_id))
        after = _table_lines(full_lines, range(end_line, len(full_lines)), section_id)
        rows = [table_cells(line, strict=True) for line in (*reversed(before), *lines, *after)]
    values = {}
    metadata = []
    for index, cells in enumerate(rows):
        if len(cells) != 2:
            raise ValueError("定义映射需要两列非空原文")
        if index == 1 and _is_delimiter_cells(cells):
            if _DEFINITION_KEYS.get(_definition_key(rows[0][0])):
                raise ValueError("定义映射表头有歧义")
            continue
        key, value = _definition_key(cells[0]), _cell_content(cells[1])
        if not key or not value or _is_delimiter_cells([key, value]):
            raise ValueError("定义映射需要两列非空原文和有效分隔行")
        if unsafe_definition_value(key):
            raise ValueError("定义映射包含表达式、条件或多个选项")
        if role := _DEFINITION_KEYS.get(key):
            if role in values or unsafe_definition_value(value):
                raise ValueError("定义映射行不完整或有歧义")
            values[role] = value
        elif re.fullmatch(r"来源(?:表|字段|列)名?", key) or any(
            pattern.fullmatch(key) for pattern in _EXTRACTION_KEYS.values()
        ):
            raise ValueError("定义映射包含其他来源声明")
        else:
            metadata.append(value)
    name = values["name"]
    table = _unquote_identifier(values["table"])
    column = _unquote_identifier(values["column"])
    if not name or not _table_parts(table) or not _IDENTIFIER.fullmatch(column):
        raise ValueError("定义需要唯一来源表与单一物理列")
    # Exempt only whole calendar dates and standalone aggregates of this column.
    for value in metadata:
        folded = _fold(value)
        if _ISO_DATE.fullmatch(folded):
            try:
                date.fromisoformat(folded)
            except ValueError as exc:
                raise ValueError("定义映射包含无效日期") from exc
            continue
        aggregate = _AGGREGATE.fullmatch(value)
        if aggregate and aggregate[1] == column:
            continue
        # Keep Chinese annotations distinct from calls before NFKC folds their brackets.
        value = re.sub(r"（([\u4e00-\u9fff、，；\s]+)）", r"【\1】", value)
        if "-" in _fold(value) or unsafe_definition_value(value):
            raise ValueError("定义映射包含表达式、条件或多个选项")
    return name, table, column


def direct_mapping(text, names, table, column, *, condition=None, allow_fragment=False):
    """Require a complete, affirmative declaration, including its owning subject."""
    text = _unquote_identifier(_term(text)).rstrip("。.")
    subject = "|".join(re.escape(_term(name)) for name in names if name)
    table = re.escape(_term(table))
    column = re.escape(_term(column).split(".")[-1])
    physical = rf"{table}\s*(?:\.|的\s*(?:字段|列)?|,\s*(?:字段|列))\s*{column}"
    if allow_fragment and re.fullmatch(
        rf"(?:{subject})?\s*(?:{physical}|{table}\s+/\s+{column})", text
    ):
        return True
    if condition:
        suffix = rf"[,;。]\s*(?:条件|筛选|过滤|where)\s*:?\s*{re.escape(_term(condition))}$"
        text, count = re.subn(suffix, "", text)
        if not count:
            return False
        text = text.rstrip()
    if binding_expression(text) or re.search(r"或|条件|筛选|过滤", text):
        return False
    return bool(
        re.fullmatch(
            rf"(?:{subject})\s*(?:对应|映射到|绑定到|使用|为|:|(?:指|是)[^。;\n]+。来源表)\s*{physical}",
            text,
        )
    )


def grounded_identifiers(excerpts, table, columns):
    """A verified receipt must still have one source containing all its identifiers."""
    return any(
        all(_matches_mapping(value, folded, identifier=True) for value in (table, *columns))
        for folded in map(_fold, excerpts)
    )


def _definition_span(mention, item, text, full_lines):
    """Only a whole name row can own an extended metadata citation."""
    first, last = item["start_line"], item["end_line"]
    if (
        not full_lines
        or last > len(full_lines)
        or last < first + 2
        or item.get("start_offset") is not None
        or not all(mention.get(k) for k in ("doc_id", "version_id", "section_id"))
    ):
        return None
    try:
        rows = list(_table_lines(full_lines, range(first - 1, last), mention["section_id"]))
    except ValueError:
        return None
    if len(rows) != last - first + 1 or rows[mention["start_line"] - first] != text:
        return None
    return "\n".join(rows)


def _interval(item):
    """Half-open coordinates. A whole line ends at the next line's start."""
    first, last = item["start_line"], item["end_line"]
    left, right = item.get("start_offset"), item.get("end_offset")
    if type(first) is not int or type(last) is not int or not 1 <= first <= last:
        return None
    if left is None and right is None:
        return (first, 0), (last + 1, 0)
    if first == last and type(left) is int and type(right) is int and 0 <= left < right:
        return (first, left), (last, right)
    return None


def _negated_prefix(prefix: str) -> bool:
    """Return True when the text preceding a contained candidate leaves it under odd negation."""
    stack: list[bool] = []
    quote = ""
    i = 0
    length = len(prefix)
    while i < length:
        ch = prefix[i]
        if quote:
            if ch == quote and (i == 0 or prefix[i - 1] != "\\"):
                quote = ""
            i += 1
            continue
        if ch in "\"'`":
            quote = ch
        elif ch == "(":
            before = prefix[:i].rstrip()
            negated = bool(re.search(r"(?:(?<![a-zA-Z0-9_])not|!)$", before, re.I))
            stack.append(negated)
        elif ch == ")" and stack:
            stack.pop()
        i += 1
    if quote:
        return False
    trailing_not = bool(re.search(r"(?:(?<![a-zA-Z0-9_])not|!)\s*$", prefix, re.I))
    return (sum(stack) + int(trailing_not)) % 2 == 1


def _candidate_prefix(mention, item, text):
    lines = text.split("\n")
    if len(lines) != mention["end_line"] - mention["start_line"] + 1:
        return ""
    start = item["start_line"] - mention["start_line"]
    prefix_lines = lines[:start]
    if item.get("start_offset") is not None:
        base = mention.get("start_offset") or 0
        offset = max(0, item["start_offset"] - base)
        prefix_lines.append(lines[start][:offset])
    return "\n".join(prefix_lines)


def _candidate_text(mention, item, text, full_lines):
    lines = text.split("\n")
    if len(lines) != mention["end_line"] - mention["start_line"] + 1:
        return None
    start = item["start_line"] - mention["start_line"]
    if item.get("start_offset") is None:
        return "\n".join(lines[start : start + item["end_line"] - item["start_line"] + 1])
    line = lines[start]
    left, right = item["start_offset"], item["end_offset"]
    if mention.get("start_offset") is not None:
        # The mention itself was sliced. Its edges cannot prove a token boundary.
        if not full_lines or item["start_line"] > len(full_lines):
            return None
        frozen = full_lines[item["start_line"] - 1]
        line = frozen.get("text") if isinstance(frozen, dict) else frozen
        if not isinstance(line, str) or mention["end_offset"] > len(line):
            return None
        if line[mention["start_offset"] : mention["end_offset"]] != text:
            return None
    if right > len(line):
        return None
    # A slice through an identifier must not manufacture a token boundary.
    if any(
        0 < edge < len(line)
        and re.search(r"[a-z0-9_]$", _fold(line[edge - 1]))
        and re.match(r"[a-z0-9_]", _fold(line[edge]))
        for edge in (left, right)
    ):
        return None
    return line[left:right]


_COLUMN_REFERENCE = re.compile(r"(?<![a-z0-9_.])[a-z_][a-z0-9_]*(?:\s*\.\s*[a-z_][a-z0-9_]*)*")


def _confirmed_column(column, table, references):
    column = _term(column)
    qualifier, _, name = column.rpartition(".")
    if not _IDENTIFIER.fullmatch(name) or ("." in column and not qualifier):
        return False
    if qualifier and not _qualifier_matches(qualifier, table["table_fqn"]):
        return False
    if sum(_term(c["name"]) == name for c in table["columns"]) != 1:
        return False
    # Check the full occurrence, including any source qualifier omitted by the model.
    return any(
        (ref == column or ref.endswith("." + column))
        and ("." not in ref or _qualifier_matches(ref.rsplit(".", 1)[0], table["table_fqn"]))
        for ref in references
    )


def _in_scope(item, project, release):
    return item.get("project_id", project) == project and item.get("release_id", release) == release


def _hint_term(item):
    return _term(
        item.get("term")
        or item.get("normalized_term")
        or item.get("concept_name")
        or item.get("logical_field")
    )


def _matches_term(binding, term):
    return _hint_term(binding) == term or any(
        _term(alias) == term for alias in binding.get("synonyms") or ()
    )


def _requests_binding(text):
    stripped = re.sub(r"《[^》\n]+》", "", text)
    for clause in re.split(r"[。！？；，,;\n]|但|然而", stripped):
        for keyword in re.finditer(r"查询(次数|频次|频率)?|取数|绑定|逻辑字段|维度|枚举", clause):
            before = clause[: keyword.start()]
            after = clause[keyword.end() :]
            if (
                keyword[1]
                and not re.search(
                    r"请|列出|找出|查找|获取|需要|用于|按|支持|通过|根据|筛选|过滤|条件",
                    before,
                )
                and (
                    (re.search(r"\|\s*$", before) and re.match(r"^\s*\|", after))
                    or re.match(r"^(?:累计|统计|排序|分布|来源)(?![=<>])", after)
                )
            ):
                continue
            if not re.search(
                r"无需|无须|禁止|严禁|不得|不必|不用|不能|不可|不应|不需|不再|不允许|不支持|不涉及|不\s*$",
                before,
            ):
                return True
            break
    return False


def classify_binding_need(
    statement,
    *,
    existing_c_bindings=(),
    recall_candidates=(),
    has_explicit_mapping=False,
    bound_refs=(),
):
    def get(key):
        return statement.get(key) if isinstance(statement, dict) else getattr(statement, key, None)

    kind = get("statement_type")
    if kind in {"process", "reference", "skip", "catalog", "directory"}:
        return "not_required"
    if bound_refs:
        return (
            "reused"
            if any(
                (b.get("ref") or b.get("binding_ref")) in bound_refs for b in existing_c_bindings
            )
            else "bound"
        )
    text = get("assertion") or ""
    explicit_false = get("requires_binding") is False and get("query_required") is False
    needs_binding = (
        has_explicit_mapping
        or get("requires_binding")
        or get("query_required")
        or kind in {"concept", "dimension", "enum", "enumeration"}
        or get("object") in {"概念", "维度", "枚举"}
        or (not explicit_false and _requests_binding(text))
    )
    if not needs_binding:
        return "not_required"
    term = _term(get("target") or get("normalized_term"))
    viable = [row for row in recall_candidates if not row.get("exclusion_reason")]
    matches = [
        b
        for b in existing_c_bindings
        if term and _matches_term(b, term) and not b.get("exclusion_reason")
    ]
    if len(matches) > 1 or len(viable) > 1 or any(r.get("has_alternative") for r in viable):
        return "ambiguous_candidates"
    if matches or any(
        r.get("binding_ref") or r.get("evidence_source") == "existing_c_binding" for r in viable
    ):
        return "existing_synonym_binding"
    if has_explicit_mapping or (recall_candidates and not viable):
        return "missing_b_metadata"
    return "missing_physical_declaration"


class CandidateIndex:
    def __init__(
        self, manifest, *, recall_index=None, project_id=None, release_id=None, manifest_digest=None
    ):
        if (
            recall_index is not None
            and recall_index.manifest is not manifest
            and recall_index.manifest != manifest
        ):
            raise ValueError("候选索引与冻结清单不一致")
        self.recall_index = recall_index or CandidateRecallIndex(
            manifest, project_id=project_id, release_id=release_id, manifest_digest=manifest_digest
        )
        if any(
            value is not None and value != actual
            for value, actual in (
                (project_id, self.recall_index.project_id),
                (release_id, self.recall_index.release_id),
                (manifest_digest, self.recall_index.manifest_digest),
            )
        ):
            raise ValueError("候选索引与冻结发布不一致")
        self.candidates = defaultdict(list)
        self.scope = {}

    def _key(self, item, term):
        if any(item.get(k, value) != value for k, value in self.scope.items()):
            return None
        scope = tuple(item.get(k, self.scope.get(k)) for k in ("doc_id", "version_id"))
        return (*scope, item["section_id"], _term(term))

    def load_document(self, data):
        self.candidates.clear()
        self.scope = {k: data[k] for k in ("doc_id", "version_id") if k in data}
        owners = defaultdict(list)
        for mention in data.get("mentions", ()):
            if mention.get("statement_type") in _BINDING_TYPES and (span := _interval(mention)):
                key = self._key(mention, mention["normalized_term"])
                owners[key].append((span, mention.get("mention_id")))
        for item in data.get("candidates", []):
            if not item.get("physical_mapping_blocked") and not any(
                item.get(k) is not None for k in _DECLARATIONS
            ):
                continue
            key = self._key(item, item["term"])
            span = _interval(item)
            if not key or not key[-1] or not span:
                continue
            owner = None
            if "mentions" in data:
                # Check the entire frozen snapshot, even when only one target is requested.
                matches = [
                    (other, mid)
                    for other, mid in owners[key]
                    if other[0] < span[1] and span[0] < other[1]
                ]
                if len(matches) != 1:
                    continue
                owner = matches[0]
            self.candidates[key].append((item, span, owner))

    @cached_property
    def tables(self):
        tables = defaultdict(list)
        for payload in self.recall_index.tables.values():
            name = _table_parts(payload["table_fqn"])
            for key in {name, name[-2:]}:
                tables[key].append(payload)
        for ref in self.recall_index.quarantine:
            if ref.startswith("table:"):
                name = _table_parts(ref[6:])
                tables.pop(name, None)
                tables.pop(name[-2:], None)
        return tables

    def _project(self, item, text, mention_text, *, prefix_text="", full_lines=None):
        blocked = {"physical_mapping_blocked": True}
        if not self.recall_index.in_scope(item) or item.get("role_verified") is False:
            return blocked
        fields = {k: item[k] for k in _DECLARATIONS if item.get(k) is not None}
        columns = fields.get("proposed_columns", [fields.get("proposed_column")])
        if (
            not isinstance(columns, list)
            or not columns
            or not all(isinstance(c, str) for c in columns)
            or not fields.get("proposed_table_ref")
        ):
            return blocked
        folded = _fold(text)
        if any(
            not isinstance(v, str)
            or not _matches_mapping(v, folded, identifier=k != "proposed_predicate")
            for k, value in fields.items()
            for v in (value if k == "proposed_columns" else [value])
        ):
            return blocked
        if condition := fields.get("proposed_predicate"):
            from .semantic_verify import _grounded_filter_expression

            scoped_text = f"NOT ({text})" if _negated_prefix(prefix_text) else text
            if not _grounded_filter_expression(condition, scoped_text) or (
                text != mention_text and not _grounded_filter_expression(condition, mention_text)
            ):
                return blocked
        for name in ("proposed_table_ref", "proposed_column"):
            if name in fields:
                fields[name] = _unquote_identifier(fields[name])
        columns = [_unquote_identifier(c) for c in columns]
        if "proposed_columns" in fields:
            fields["proposed_columns"] = columns
        if (
            "proposed_column" in fields
            and "proposed_columns" in fields
            and fields["proposed_column"] != columns[0]
        ):
            return blocked
        try:
            binding = definition_rows(
                text,
                full_lines=full_lines,
                end_line=item["end_line"] if full_lines is not None else None,
                section_id=item["section_id"],
            )
        except ValueError:
            return blocked
        if binding:
            name, table, column = binding
            if (
                (
                    _term(name) != _term(item["term"])
                    and not _term(name).startswith(_term(item["term"]) + " ")
                )
                or fields.get("proposed_predicate")
                or _term(table) != _term(fields["proposed_table_ref"])
                or [_term(column)] != [_term(c) for c in columns]
            ):
                return blocked
        elif not any(
            k in fields for k in ("proposed_columns", "proposed_predicate", "proposed_role_alias")
        ):
            direct_target = text
            if (
                full_lines
                and item.get("start_offset") is not None
                and item.get("start_line") == item.get("end_line")
                and 1 <= item["start_line"] <= len(full_lines)
            ):
                frozen_row = full_lines[item["start_line"] - 1]
                row_text = frozen_row.get("text") if isinstance(frozen_row, dict) else frozen_row
                if isinstance(row_text, str):
                    direct_target = row_text
            if not direct_mapping(
                direct_target,
                [item["term"]],
                fields["proposed_table_ref"],
                columns[0],
                allow_fragment=True,
            ):
                return blocked
        matches = self.tables.get(_table_parts(fields["proposed_table_ref"]), ())
        if len(matches) != 1:
            return blocked
        references = {
            re.sub(r"\s+", "", m.group())
            for m in _COLUMN_REFERENCE.finditer(_unquote_identifier(folded))
        }
        declarations = set(columns)
        if "proposed_column" in fields:
            declarations.add(fields["proposed_column"])
        if not all(_confirmed_column(column, matches[0], references) for column in declarations):
            return blocked
        return dict(fields, b_column_verified=True)

    def enrich(self, mention, text, *, full_lines=None):
        kind = mention.get("statement_type")
        if kind not in _BINDING_TYPES and kind not in {"formula", "metric"}:
            return mention
        if not self.recall_index.in_scope(mention):
            return mention
        term = mention["normalized_term"]
        candidates = []
        if kind in _BINDING_TYPES and (span := _interval(mention)):
            for item, anchor, owner in self.candidates.get(self._key(mention, term), ()):
                if owner is not None and owner != (span, mention.get("mention_id")):
                    continue
                if not span[0] <= anchor[0] < anchor[1] <= span[1]:
                    if (
                        owner is None
                        or kind != "definition"
                        or not anchor[0] <= span[0] < span[1] <= anchor[1]
                        or mention["start_line"] != mention["end_line"]
                        or mention.get("start_offset") is not None
                        or not definition_name_row(text)
                    ):
                        continue
                    excerpt = _definition_span(mention, item, text, full_lines)
                    evidence = {"physical_mapping_blocked": True}
                    if excerpt and not item.get("physical_mapping_blocked"):
                        evidence = self._project(item, excerpt, text, full_lines=full_lines)
                    if evidence.get("b_column_verified"):
                        evidence["definition_anchor"] = {
                            k: mention[k] for k in ("doc_id", "version_id", "section_id")
                        } | {
                            "start_line": item["start_line"],
                            "end_line": item["end_line"],
                            "owner_line": mention["start_line"],
                        }
                elif item.get("physical_mapping_blocked"):
                    evidence = {"physical_mapping_blocked": True}
                else:
                    excerpt = _candidate_text(mention, item, text, full_lines)
                    if excerpt is None:
                        continue
                    prefix = _candidate_prefix(mention, item, text) if anchor != span else ""
                    evidence = self._project(
                        item, excerpt, text, prefix_text=prefix, full_lines=full_lines
                    )
                    if owner is None and anchor != span and evidence.get("b_column_verified"):
                        continue
                if evidence not in candidates:
                    candidates.append(evidence)
        if candidates:
            return dict(mention, physical_candidates=candidates)
        if classify_binding_need(dict(mention, assertion=text)) == "not_required":
            return mention
        rows = self.recall_index.recall(term)
        return dict(mention, recalled_candidates=rows) if rows else mention


def _candidate_id(row):
    return "candidate:" + digest({k: v for k, v in row.items() if k != "candidate_id"})[:24]


class CandidateRecallIndex:
    """One frozen manifest. Hints rank existing physical facts, never grant access."""

    def __init__(
        self,
        manifest,
        *,
        project_id=None,
        release_id=None,
        manifest_digest=None,
        max_candidates=8,
        existing_c_bindings=(),
        confirmed_aliases=(),
        trusted_lineage=(),
        quarantine=(),
    ):
        self.manifest = manifest
        self.project_id = manifest.get("project_id") if project_id is None else project_id
        self.release_id = manifest.get("release_id") if release_id is None else release_id
        self.manifest_digest = (
            manifest_digest
            or manifest.get("manifest_digest")
            or manifest.get("published_digest")
            or digest(manifest)
        )
        self.max_candidates = max(0, int(max_candidates))
        self.quarantine = set(manifest.get("quarantine", ())).union(quarantine)
        self._cache = {}
        self._exclusions = set()
        self._sources = (
            ("existing_c_binding", existing_c_bindings),
            ("confirmed_alias", confirmed_aliases),
            ("trusted_lineage", trusted_lineage),
        )

    @cached_property
    def _c_nodes(self):
        return {
            n["id"]: n
            for n in self.manifest.get("graph", ())
            if n.get("zone") == "C"
            and n.get("kind") in {"concept", "binding", "dataset", "field"}
            and n["id"] not in self.quarantine
            and self.in_scope(n)
            and self.in_scope(n["payload"])
        }

    def _graph_hints(self):
        # S07 stores the physical proof separately from the C binding node.
        nodes = self._c_nodes
        for ref, node in nodes.items():
            if node["kind"] != "binding" or not node.get("sql_eligible"):
                continue
            binding = node["payload"]
            concept = nodes.get(binding.get("concept_ref"))
            proof = self.manifest.get("evidence", {}).get(ref, {})
            if (
                not concept
                or concept["kind"] != "concept"
                or not self.in_scope(proof)
                or not proof.get("sql_eligible")
                or proof.get("status") != "valid"
                or proof.get("batch_id") != self.manifest.get("b_version")
                or len(binding.get("fields", ())) != 1
            ):
                continue
            data = concept["payload"]
            hint = dict(
                table_fqn=proof.get("table_ref"),
                physical_column=proof.get("column"),
                logical_field=binding["fields"][0],
                model=binding.get("model"),
                dataset=binding.get("dataset"),
                role_alias=binding.get("role_alias"),
                required_condition=binding.get("filter_predicate"),
                binding_ref=ref,
            )
            yield (
                "existing_c_binding",
                dict(hint, term=data.get("display_name") or concept.get("name")),
            )
            for alias in data.get("synonyms") or ():
                yield "confirmed_alias", dict(hint, term=alias)

    @cached_property
    def _hints(self):
        hints = defaultdict(list)
        if not self.in_scope(self.manifest):
            return hints
        sources = defaultdict(list)
        for source, item in self._graph_hints():
            sources[source].append(item)
        for source, items in self._sources:
            for item in sorted([*sources[source], *items], key=digest):
                if self.in_scope(item):
                    hints[_hint_term(item)].append((source, item))
        return hints

    def in_scope(self, item):
        return _in_scope(item, self.project_id, self.release_id)

    @property
    def exclusions(self):
        # Keep authorization diagnostics local and free of rejected identifiers.
        return [{"exclusion_reason": reason} for reason in sorted(self._exclusions)]

    @cached_property
    def tables(self):
        tables = {}
        denied = set()
        if not self.in_scope(self.manifest):
            return tables
        for node in self.manifest.get("graph", ()):
            if node.get("zone") != "B" or node.get("kind") != "table":
                continue
            payload = node["payload"]
            if not self.in_scope(node) or not self.in_scope(payload):
                self._exclusions.add("outside_frozen_scope")
                continue
            fqn = _term(payload.get("table_fqn"))
            if not _table_parts(fqn):
                continue
            if node.get("id") in self.quarantine or "table:" + fqn in self.quarantine:
                self._exclusions.add("quarantined")
            elif payload.get("query_policy") != "queryable":
                self._exclusions.add("not_queryable")
            elif fqn in tables:
                self._exclusions.add("ambiguous_table")
            else:
                tables[fqn] = payload
                continue
            denied.add(fqn)
        return {name: tables[name] for name in sorted(tables.keys() - denied)}

    @cached_property
    def _columns(self):
        columns = {}
        for fqn, table in self.tables.items():
            by_name = defaultdict(list)
            for column in table.get("columns", ()):
                if isinstance(column, str):
                    column = {"name": column}
                if self.in_scope(column) and (name := _term(column.get("name"))):
                    by_name[name].append(column)
            try:
                grains = _normalize_grain_candidates(
                    table.get("grain_candidates", table.get("grain", []))
                )
            except ValueError:
                grains = []
            grain = grains[0] if len(grains) == 1 else []
            partitions = table.get("partition_columns", [])
            reason = None
            if not grain or len(set(map(_term, grain))) != len(grain):
                reason = "missing_unique_grain"
            elif not isinstance(partitions, list) or any(
                len(by_name.get(_term(c), ())) != 1 for c in [*grain, *partitions]
            ):
                reason = "missing_grain_or_partition_column"
            for name, matches in sorted(by_name.items()):
                if not _IDENTIFIER.fullmatch(name) or len(matches) != 1:
                    self._exclusions.add("ambiguous_column")
                    continue
                col = matches[0]
                columns[fqn, name] = dict(
                    table_fqn=table["table_fqn"],
                    physical_column=col["name"],
                    grain=grain,
                    partition_columns=partitions,
                    data_type=col.get("data_type") or col.get("type"),
                    required_condition=table.get("required_condition"),
                    exclusion_reason=reason,
                    comment=_term(col.get("comment") or col.get("description")),
                )
        return columns

    def _matches(self, term):
        hinted = set()
        for source, hint in self._hints.get(term, ()):
            table = _term(
                hint.get("table_fqn") or hint.get("proposed_table_ref") or hint.get("source")
            )
            column = _term(
                hint.get("physical_column") or hint.get("proposed_column") or hint.get("column")
            )
            key = table, column
            if key not in self._columns:
                self._exclusions.add("missing_b_metadata")
                continue
            hinted.add(key)
            yield self._columns[key], source, hint
        for key, col in self._columns.items():
            if key in hinted:
                continue
            if term in key[1]:
                yield col, "b_column_name", {}
            elif term in col["comment"]:
                yield col, "b_column_comment", {}

    def recall(self, normalized_term, *, max_candidates=None):
        term = _term(normalized_term)
        limit = self.max_candidates
        if max_candidates is not None:
            limit = min(limit, max(0, int(max_candidates)))
        if not term or not limit:
            return []
        key = self.project_id, self.release_id, term
        if key not in self._cache:
            self._cache[key] = self._recall(term, digest(*key, self.manifest_digest))
        return deepcopy(self._cache[key][:limit])

    def _filter_column(self, table, name, dataset):
        if not dataset:
            return _term(name)
        ds = self._c_nodes.get(f"dataset:{dataset}")
        field = self._c_nodes.get(f"field:{dataset}.{name}")
        if not ds or not field or ds["kind"] != "dataset" or field["kind"] != "field":
            return None
        data = ds["payload"]
        if _term(data.get("table_ref") or data.get("source")) != _term(table):
            return None
        payload = field["payload"]
        return _term(payload.get("column") or payload.get("expression", {}).get("sql"))

    def _valid_condition(self, table, condition, dataset):
        if not isinstance(condition, str):
            return False
        try:
            node = _parse_single_sql(condition)
            _validate_filter_ast(node)
            return all(
                (_term(table), self._filter_column(table, c.name, dataset)) in self._columns
                and (
                    not c.table or _qualifier_matches(".".join(p.name for p in c.parts[:-1]), table)
                )
                for c in _columns_from_node(node)
            )
        except ValueError:
            return False

    def _recall(self, term, scope):
        viable, excluded = [], []
        seen = set()
        for col, source, hint in self._matches(term):
            row = dict(col)
            del row["comment"]
            row.update(
                scope_digest=scope,
                logical_field=hint.get("logical_field"),
                binding_ref=hint.get("binding_ref") or hint.get("ref"),
                model=hint.get("model"),
                dataset=hint.get("dataset"),
                role_alias=hint.get("role_alias"),
                evidence_source=source,
                match_reason={
                    "existing_c_binding": "冻结版本已有概念绑定",
                    "confirmed_alias": "已确认别名命中",
                    "trusted_lineage": "可信来源关系命中",
                    "b_column_name": "列名命中",
                    "b_column_comment": "列注释命中",
                }[source],
            )
            if hint.get("grain") and list(hint["grain"]) != row["grain"]:
                row["exclusion_reason"] = "grain_mismatch"
            condition = hint.get("required_condition") or hint.get("filter_predicate")
            if condition and row["required_condition"] not in (None, condition):
                row["exclusion_reason"] = "condition_mismatch"
            row["required_condition"] = condition or row["required_condition"]
            if row["role_alias"] is not None and (
                not isinstance(row["role_alias"], str)
                or not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]{0,47}", row["role_alias"])
            ):
                row["exclusion_reason"] = "invalid_role"
            if row["required_condition"] is not None and not self._valid_condition(
                row["table_fqn"],
                row["required_condition"],
                row["dataset"]
                if condition and (source == "existing_c_binding" or row["binding_ref"])
                else None,
            ):
                row["exclusion_reason"] = "unverified_condition"
            if row["exclusion_reason"]:
                if len(excluded) < self.max_candidates:
                    excluded.append(row)
                continue
            identity = (
                row["table_fqn"],
                row["physical_column"],
                row["model"],
                row["dataset"],
                row["logical_field"],
                row["binding_ref"],
                row["role_alias"],
                row["required_condition"],
            )
            if identity in seen:
                continue
            seen.add(identity)
            viable.append(row)
            # Keep one extra match internally to detect ambiguity even at limit one.
            if len(viable) > self.max_candidates:
                break
        rows = (viable + excluded)[: self.max_candidates]
        for row in rows:
            row["has_alternative"] = len(viable) > 1
            row["candidate_id"] = _candidate_id(row)
        return rows


def select_verified_recall_candidate(
    candidates, *, selected_candidate_id, dual_verified, independent_evidence
):
    """Use the original server-side recall rows and only the model's selected ID."""
    selected = [c for c in candidates if c.get("candidate_id") == selected_candidate_id]
    if not selected_candidate_id or len(selected) != 1:
        reason = "未选择本次召回中的唯一候选编号"
    elif selected[0].get("exclusion_reason"):
        reason = selected[0]["exclusion_reason"]
    elif selected_candidate_id != _candidate_id(selected[0]) or not selected[0].get("grain"):
        reason = "候选与冻结表列或粒度证明不一致"
    elif (
        selected[0]["has_alternative"]
        or sum(not c.get("exclusion_reason") for c in candidates) != 1
    ):
        reason = "存在第二个未排除的合理候选"
    elif independent_evidence is not True:
        reason = "缺少独立业务对应证据"
    elif dual_verified is not True:
        reason = "未通过两位独立核验者确认"
    else:
        return dict(
            status="verified_recall_candidate",
            candidate=deepcopy(selected[0]),
            evidence_difference=None,
        )
    return dict(status="pending_verification", candidate=None, evidence_difference=reason)


def receipts_for(sources, fingerprint):
    result = []
    for row in sources:
        ids = {
            mid
            for link in row.rules
            if link["fingerprint"] == fingerprint
            for mid in link["mention_ids"]
        }
        for mention in row.mentions:
            if mention["mention_id"] in ids:
                result.extend(mention.get("physical_candidates", ()))
    return result
