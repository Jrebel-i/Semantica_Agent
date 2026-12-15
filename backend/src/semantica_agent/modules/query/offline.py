"""Shared pre-parser gate for uploaded historical and gold queries."""

import sqlglot

# Some non-query commands trigger a parser warning containing the input. Reject
# these tokens before S09 parsing, including nested commands and second statements.
_QUERY_TOKENS = frozenset(
    """
SELECT WITH ALIAS DISTINCT VAR IDENTIFIER L_PAREN R_PAREN DOT COMMA STAR
FROM JOIN LEFT OUTER INNER ON WHERE GROUP_BY HAVING ORDER_BY ASC DESC LIMIT
STRING NUMBER TRUE FALSE NULL IS BETWEEN IN LIKE AND OR NOT EQ NEQ LT LTE GT GTE
PLUS DASH SLASH MOD CASE WHEN THEN ELSE END IF CAST AS DATE TIMESTAMP BOOLEAN
INT BIGINT SMALLINT FLOAT DOUBLE DECIMAL VARCHAR CHAR EXISTS
""".split()
)


def check_tokens(sql: str, dialect: str) -> None:
    tokens = sqlglot.tokenize(sql, read=dialect.lower())
    if tokens and tokens[-1].token_type.name == "SEMICOLON":
        tokens.pop()
    if (
        not tokens
        or tokens[0].token_type.name not in {"SELECT", "WITH"}
        or any(t.token_type.name not in _QUERY_TOKENS for t in tokens)
    ):
        raise ValueError
