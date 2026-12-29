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


class PatternError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__("无法安全提取已映射的历史查询")


@dataclass(frozen=True)
class SqlPatternEvidence(Hint):
    columns: list[str]
    joins: list[list[str]]
    filters: list[list[str]]
    aggregations: list[list[str]]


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
        raise PatternError("SQL_SENSITIVE_OR_REDACTED")
    try:
        check_tokens(sql, dialect)
    except ValueError:
        raise PatternError("SQL_UNSAFE_OR_NON_READONLY") from None
    tree = parse_readonly(sql, dialect)
    for node in tree.find_all(exp.Identifier):
        if not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]{0,119}", node.name) or re.search(
            r"\d{6,}", node.name
        ):
            raise PatternError("SQL_SENSITIVE_OR_REDACTED")
    return tree


def extract(sql: str, dialect: str, manifest: dict, *, mode="mapped") -> Hint:
    code = "SQL_DIALECT_OR_SYNTAX_INVALID"
    try:
        if mode not in ("mapped", "discovery"):
            raise ValueError
        if (
            mode == "discovery"
            and isinstance(sql, str)
            and re.search(
                r"(?i)<redacted(?::[^>]*)?>|\[redacted\]", unicodedata.normalize("NFKC", sql)
            )
        ):
            raise PatternError("SQL_SENSITIVE_OR_REDACTED")
        return _hint(_parse(sql, dialect), dialect, manifest, mode)
    except PatternError as exc:
        code = exc.code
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
    raise PatternError(code)


def _hint(tree, dialect, manifest, mode):
    catalog = {
        n["payload"]["table_fqn"]: {c["name"] for c in n["payload"]["columns"]}
        for n in manifest["graph"]
        if n["zone"] == "B"
        and n["kind"] == "table"
        and n["id"] not in manifest["quarantine"]
        and n["payload"]["query_policy"] == "queryable"
    }
    # This is a historical usage signal, never permission to run a partitionless scan.
    blocked = {ref[6:].casefold() for ref in manifest["quarantine"] if ref.startswith("table:")}
    blocked.update(
        n["payload"]["table_fqn"].casefold()
        for n in manifest["graph"]
        if n["zone"] == "B" and n["kind"] == "table" and n["payload"]["query_policy"] != "queryable"
    )
    for table in tree.find_all(exp.Table):
        if ".".join((table.catalog, table.db, table.name)).casefold() in blocked:
            raise PatternError("SQL_TABLE_QUARANTINED_OR_UNQUERYABLE")
    try:
        analysis = analyze(tree, catalog, {})
    except ValueError as exc:
        if str(exc).startswith("未知物理表"):
            raise PatternError("SQL_TABLE_NOT_IN_B1") from None
        if "字段" in str(exc) or "通配符" in str(exc):
            raise PatternError("SQL_COLUMN_NOT_FOUND") from None
        raise
    if not analysis.columns or manifest["policy"]["project_type"] != "warehouse":
        raise PatternError("SQL_COLUMN_NOT_FOUND")
    if mode == "mapped":
        # An R0 release has no semantic mappings to validate, even for a self-join.
        if not manifest["evidence"]:
            raise PatternError("SQL_MAPPING_UNMAPPED_OR_AMBIGUOUS")
        try:
            joins = check_grain(tree, analysis, manifest)
        except (AppError, ValueError):
            raise PatternError("SQL_GRAIN_UNVERIFIED") from None
        try:
            # A static import cannot use a live schema to rehabilitate quarantined
            # fields. Count only mappings present in the frozen release graph.
            active = {node["id"] for node in manifest["graph"]} - manifest["quarantine"].keys()
            evidence = {k: v for k, v in manifest["evidence"].items() if k in active}
            refs = check_mapping(
                tree,
                analysis,
                dict(manifest, evidence=evidence),
                set(),
                dialect=dialect,
                joins=joins,
            )
            mapped_fields = sum(ref.startswith("field:") for ref in refs)
            datasets = sum(ref.startswith("dataset:") for ref in refs)
            if mapped_fields != len(set(analysis.columns.values())) or datasets != len(
                analysis.tables
            ):
                raise ValueError
        except (AppError, ValueError):
            raise PatternError("SQL_MAPPING_UNMAPPED_OR_AMBIGUOUS") from None
    tables = sorted(checked(name, 160) for name in analysis.tables)
    template_hash, fields = _pattern(tree, analysis)
    aggregates = sorted({node.key.upper() for node in tree.find_all(exp.AggFunc)})
    summary = f"来源表 {'、'.join(tables)}；字段 {'、'.join(fields)}"
    summary += f"；聚合 {'、'.join(aggregates) or '无'}"
    if mode == "discovery":
        # Only catalog origins and allowlisted AST node kinds may leave the parser.
        def origins(node):
            return [
                ".".join(analysis.columns[id(c)])
                for c in node.find_all(exp.Column)
                if id(c) in analysis.columns
            ]

        return SqlPatternEvidence(
            template_hash,
            checked(summary, 400),
            tables,
            fields[:5],
            sorted(set(origins(tree))),
            [origins(j.args["on"]) for j in tree.find_all(exp.Join)],
            [[p.key, *origins(p)] for p in tree.find_all(exp.Where, exp.Having)],
            [
                [a.key, *(["distinct"] if isinstance(a.this, exp.Distinct) else []), *origins(a)]
                for a in tree.find_all(exp.AggFunc)
            ],
        )
    return Hint(template_hash, checked(summary, 400), tables, fields[:5])
