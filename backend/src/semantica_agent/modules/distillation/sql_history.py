"""S11.3 static history patterns. Neither SQL nor executable plans leave this module."""

import re
import unicodedata
from dataclasses import dataclass

from sqlglot import exp
from sqlglot.errors import SqlglotError

from semantica_agent.core.errors import AppError
from semantica_agent.modules.documents.parser import ParsedLine, scan_sensitive_content
from semantica_agent.modules.query.grain import check_grain
from semantica_agent.modules.query.mapping import check_mapping
from semantica_agent.modules.query.offline import check_tokens
from semantica_agent.modules.query.syntax import analyze, parse_readonly
from semantica_agent.modules.warehouse.lineage_parser import redact_sql_and_extract_literals

from .feedback import checked, digest


@dataclass(frozen=True)
class Hint:
    template_hash: str
    summary: str
    tables: list[str]
    terms: list[str]


def _pattern(tree, analysis):
    shape = []
    fields = {}
    # Depth-first order keeps a projection in place when an alias wraps it.
    for node in tree.walk(bfs=False):
        if isinstance(node, (exp.Alias, exp.TableAlias, exp.Identifier)):
            continue
        position = node.parent if isinstance(node.parent, exp.Alias) else node
        detail = analysis.columns.get(id(node))
        if detail:
            fields[detail[1]] = None
        if isinstance(node, exp.Join):
            detail = node.side
        elif isinstance(node, exp.Ordered):
            detail = node.args.get("desc")
        elif isinstance(node, exp.DataType):
            detail = node.this.name
        shape.append((node.key, position.arg_key, position.index, detail))
    return digest(sorted(analysis.tables), shape), list(fields)


_SENSITIVE = re.compile(
    r"(?i)@|https?://|\d{11,}|bearer|token|authorization|credential|secret|passwd|password|"
    r"(?:api|access|private)[_ -]?key|密钥|密码|身份证|手机号|邮箱|凭据|"
    r"(?:^|[^a-z0-9])(?:phone|mobile|email|idcard|pwd)(?:$|[^a-z0-9])"
)


def _parse(sql, dialect):
    if (
        not isinstance(sql, str)
        or not 0 < len(sql) <= 65536
        or not isinstance(dialect, str)
        or dialect.lower() not in {"presto", "doris"}
    ):
        raise ValueError
    text = unicodedata.normalize("NFKC", sql)
    if (
        _SENSITIVE.search(text)
        or scan_sensitive_content([ParsedLine(1, text, "sql")])
        or redact_sql_and_extract_literals(text)[1]
    ):
        raise ValueError
    check_tokens(sql, dialect)
    tree = parse_readonly(sql, dialect)
    for node in tree.find_all(exp.Identifier):
        if not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]{0,119}", node.name) or re.search(
            r"\d{6,}", node.name
        ):
            raise ValueError
    return tree


def extract(sql: str, dialect: str, manifest: dict) -> Hint:
    try:
        return _hint(_parse(sql, dialect), dialect, manifest)
    except (
        AppError,
        SqlglotError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        RecursionError,
        OverflowError,
    ):
        # Do not retain a parser exception (it may include input fragments).
        pass
    raise ValueError("无法安全提取已映射的历史查询")


def _hint(tree, dialect, manifest):
    catalog = {
        n["payload"]["table_fqn"]: {c["name"] for c in n["payload"]["columns"]}
        for n in manifest["graph"]
        if n["zone"] == "B"
        and n["kind"] == "table"
        and n["id"] not in manifest["quarantine"]
        and n["payload"]["query_policy"] == "queryable"
    }
    # This is a historical usage signal, never permission to run a partitionless scan.
    analysis = analyze(tree, catalog, {})
    if not analysis.columns or manifest["policy"]["project_type"] != "warehouse":
        raise ValueError
    check_grain(tree, analysis, manifest)
    refs = check_mapping(tree, analysis, manifest, set(), dialect=dialect)
    # S09 guarantees at least one valid mapping per origin. History has no selected
    # business definition, so a second eligible mapping would be ambiguous.
    mapped_fields = sum(ref.startswith("field:") for ref in refs)
    datasets = sum(ref.startswith("dataset:") for ref in refs)
    if mapped_fields != len(set(analysis.columns.values())) or datasets != len(analysis.tables):
        raise ValueError
    tables = sorted(checked(name, 160) for name in analysis.tables)
    template_hash, fields = _pattern(tree, analysis)
    aggregates = sorted({node.key.upper() for node in tree.find_all(exp.AggFunc)})
    summary = f"来源表 {'、'.join(tables)}；字段 {'、'.join(fields)}"
    summary += f"；聚合 {'、'.join(aggregates) or '无'}"
    return Hint(template_hash, checked(summary, 400), tables, fields[:5])
