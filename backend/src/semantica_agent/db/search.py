"""Literal substring matches and ordered pagination within a fixed read snapshot."""

from sqlalchemy import Select, func, or_, select
from sqlalchemy.orm import Session

from semantica_agent.core.envelope import page_window


def can_search_in_c_locale(needle: str) -> bool:
    """Use ASCII, basic CJK and the combining dot produced by lowercasing İ."""
    return all(
        (ch.isascii() and ch != "\0") or ch == "\u0307" or "一" <= ch <= "\u9fff" for ch in needle
    )


def literal_filter(session: Session, needle: str, *columns):
    """Match a lowercased literal in any non-null column, or defer to Python."""
    if session.get_bind().dialect.name != "postgresql":
        return None
    if "\0" in needle:
        return False
    if not can_search_in_c_locale(needle):
        return None

    def matches(column):
        # C folds ASCII only. Only two other lowercase mappings produce an
        # ASCII letter or a combining dot, as checked against Python's table.
        value = column.collate("C")
        if "i" in needle or "\u0307" in needle:
            value = func.replace(value, "İ", "i\u0307")
        if "k" in needle:
            value = func.replace(value, "K", "k")
        if needle.upper() != needle:
            value = func.lower(value)
        return func.strpos(value, needle) > 0

    return or_(*(matches(col) for col in columns))


def scan_literal(session: Session, query: Select, needle: str, *columns, batch: int = 1024):
    """Stream the original projection once per matching row, in query order."""
    first = -len(columns)
    indexes = range(first, 0)
    rows = query.add_columns(*columns).execution_options(yield_per=batch)
    for row in session.connection().execute(rows):
        for i in indexes:
            if needle in row[i].lower():
                yield row[:first]
                break


def literal_page(
    session: Session, query: Select, key, start: int, size: int, needle: str, *columns
) -> tuple[int, Select]:
    """Count matching unique keys. Execute the page only when start < total."""
    predicate = literal_filter(session, needle, *columns) if needle else True
    keys = query.with_only_columns(key)
    if predicate is not None:
        matched = keys.where(predicate).order_by(None).subquery()
        total = session.scalar(select(func.count()).select_from(matched))
        return total, query.where(predicate).offset(start).limit(size)
    hits = scan_literal(session, keys, needle, *columns)
    total, ids = page_window((uid for (uid,) in hits), start, size)
    return total, query.where(key.in_(ids))
