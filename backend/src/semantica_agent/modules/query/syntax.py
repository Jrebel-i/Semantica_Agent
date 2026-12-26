"""S09 static read-only grammar and catalog analysis. Never execute submitted text."""

import re

from sqlglot import exp
from sqlglot.dialects.doris import Doris
from sqlglot.dialects.presto import Presto
from sqlglot.errors import SqlglotError
from sqlglot.tokens import TokenType

from .scopes import Analysis, analyze

__all__ = ["Analysis", "parse_readonly", "analyze", "check_function_token"]

# Positive grammar: new dialect constructs and anonymous functions are denied by default.
_NODES = frozenset(
    """
select with cte from table tablealias join subquery where group having order ordered limit
alias column identifier star distinct literal boolean null paren
and or not eq neq gt gte lt lte between in exists is like
add sub mul div mod neg case if cast datatype datatypeparam
sum avg min max count round nullif coalesce abs floor ceil lower upper trim length substring
""".split()
)
_ARGUMENTS = {
    "select": {
        "with_",
        "expressions",
        "from_",
        "joins",
        "where",
        "group",
        "having",
        "order",
        "limit",
        "distinct",
    },
    "with": {"expressions"},
    "cte": {"this", "alias"},
    "table": {"this", "catalog", "db", "alias"},
    "tablealias": {"this"},
    "subquery": {"this", "alias"},
    "join": {"this", "side", "kind", "on"},
    "distinct": {"expressions"},
    "group": {"expressions"},
    "limit": {"expression"},
    "star": set(),
    "cast": {"this", "to"},
    "datatype": {"this", "expressions"},
}
_TYPES = {
    "DATE",
    "TIMESTAMP",
    "BOOLEAN",
    "INT",
    "BIGINT",
    "SMALLINT",
    "FLOAT",
    "DOUBLE",
    "DECIMAL",
    "VARCHAR",
    "CHAR",
}


class _StrictCastMixin:
    def _parse_cast(self, strict, safe=None):
        # sqlglot folds STRING/TEXT and silently drops trailing COLLATE/DEFAULT or empty
        # DATE() params. Inspect this CAST's exact tokens before normalization.
        start = self._index
        function = self._tokens[start - 2] if start >= 2 else None
        cast = super()._parse_cast(strict, safe)
        end = self._index
        alias = self._tokens[end - 2] if end >= 2 else None
        if isinstance(cast, exp.Cast) and isinstance(cast.to, exp.DataType):
            # Scope modifier checks strictly to the target type tokens after top-level AS,
            # so source column names like CAST(t.default AS INT) remain accepted.
            depth = 0
            target_start = end
            for idx in range(start, end):
                tt = self._tokens[idx].token_type
                if tt == TokenType.L_PAREN:
                    depth += 1
                elif tt == TokenType.R_PAREN:
                    depth -= 1
                elif depth == 0 and tt == TokenType.ALIAS:
                    target_start = idx + 1
            if any(
                t.token_type in (TokenType.COLLATE, TokenType.DEFAULT)
                for t in self._tokens[target_start:end]
            ):
                raise ValueError("不支持的转换类型")
            if cast.to.this == exp.DataType.Type.DATE and not (
                alias is not None
                and alias.token_type == TokenType.ALIAS
                and alias.text.isascii()
                and alias.text.upper() == "AS"
                and self._prev is not None
                and self._prev.token_type == TokenType.DATE
                and self._prev.text.isascii()
                and self._prev.text.upper() == "DATE"
                and self._curr is not None
                and self._curr.token_type == TokenType.R_PAREN
            ):
                raise ValueError("不支持的转换类型")
            if (
                isinstance(self, _DorisParser)
                and function is not None
                and function.token_type == TokenType.VAR
                and function.text.isascii()
                and function.text.upper() == "CAST"
                and alias is not None
                and alias.token_type == TokenType.ALIAS
                and alias.text.isascii()
                and alias.text.upper() == "AS"
                and self._prev is not None
                and self._prev.token_type == TokenType.TEXT
                and self._prev.text.isascii()
                and self._prev.text.upper() == "STRING"
                and self._curr is not None
                and self._curr.token_type == TokenType.R_PAREN
            ):
                cast.to.meta["doris_string"] = True
        return cast


class _DorisParser(_StrictCastMixin, Doris.Parser):
    pass


class _PrestoParser(_StrictCastMixin, Presto.Parser):
    pass


def _check(node, sql, dialect):
    if node.key not in _NODES:
        raise ValueError(f"不支持的语法或函数 · {node.key}")
    allowed = _ARGUMENTS.get(node.key)
    if allowed is not None and any(v and k not in allowed for k, v in node.args.items()):
        raise ValueError(f"不支持的子句 · {node.key}")
    if isinstance(node, exp.Select) and not node.expressions:
        raise ValueError("SELECT 缺少投影")
    if isinstance(node, (exp.Subquery, exp.CTE, exp.Exists)) and not isinstance(
        node.this, exp.Select
    ):
        raise ValueError("子查询必须为 SELECT")
    if (
        isinstance(node, exp.Subquery)
        and not isinstance(node.parent, (exp.From, exp.Join))
        and len(node.this.expressions) != 1
    ):
        raise ValueError("值子查询必须投影单列")
    if isinstance(node, exp.Group) and any(
        isinstance(e.unnest(), exp.Literal) for e in node.expressions
    ):
        raise ValueError("分组请使用显式字段")
    if isinstance(node, exp.Ordered) and isinstance(node.this.unnest(), exp.Literal):
        raise ValueError("排序请使用显式字段")
    if isinstance(node, exp.Join) and (
        node.side not in {"", "LEFT"}
        or node.kind not in {"", "INNER", "OUTER"}
        or node.method
        or not node.args.get("on")
    ):
        raise ValueError("只允许带 ON 条件的 INNER JOIN 或 LEFT JOIN")
    if isinstance(node, exp.Identifier) and not re.fullmatch(r"[\w$]+", node.name):
        raise ValueError("不支持的标识符")
    if isinstance(node, exp.Limit) and not (
        isinstance(node.expression, exp.Literal) and node.expression.is_int
    ):
        raise ValueError("LIMIT 必须为非负整数")
    if isinstance(node, exp.DataType):
        if node.this == exp.DataType.Type.DATE and node.args.get("expressions") is not None:
            raise ValueError("不支持的转换类型")
        if node.this.name not in _TYPES:
            if not (
                dialect == "doris"
                and node.this == exp.DataType.Type.TEXT
                and not node.expressions
                and node.meta.get("doris_string")
            ):
                raise ValueError("不支持的转换类型")
    if isinstance(node, exp.Count) and (node.this is None or node.expressions):
        raise ValueError("COUNT 仅支持单个参数")
    check_function_token(node, sql, dialect)
    node.comments = None


def check_function_token(node, sql, dialect, *, logical=False):
    """Check original spelling before sqlglot normalizes dialect aliases."""
    if isinstance(node, exp.Func) and "start" in node.meta:
        token = sql[node.meta["start"] : node.meta["end"] + 1].lower()
        if logical and token == "agg" and isinstance(node, exp.Agg):
            return
        if token not in _NODES and not (dialect == "doris" and token == "ifnull"):
            raise ValueError("不支持的方言函数")


def parse_readonly(sql: str, dialect: str) -> exp.Select:
    if not isinstance(dialect, str) or (name := dialect.lower()) not in {"presto", "doris"}:
        raise ValueError("只支持 Doris 和 Presto")
    if not isinstance(sql, str) or not sql.strip() or len(sql) > 65536 or "\x00" in sql:
        raise ValueError("SQL 为空或过长")
    try:
        if name == "doris":
            dialect_obj = Doris()
            queries = _DorisParser(dialect=dialect_obj).parse(dialect_obj.tokenize(sql), sql)
        else:
            dialect_obj = Presto()
            queries = _PrestoParser(dialect=dialect_obj).parse(dialect_obj.tokenize(sql), sql)
        if len(queries) != 1 or not isinstance(queries[0], exp.Select):
            raise ValueError("只允许一条 SELECT 查询")
        tree = queries[0]
        for node in tree.walk():
            _check(node, sql, name)
        return tree
    except (SqlglotError, RecursionError, OverflowError) as exc:
        raise ValueError("SQL 语法错误或嵌套过深") from exc
