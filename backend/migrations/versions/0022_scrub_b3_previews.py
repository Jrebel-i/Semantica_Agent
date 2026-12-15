"""Remove historical raw SET and shell previews and their derived copies (#89)."""

import hashlib
import json
import re

import sqlalchemy as sa
from alembic import op

revision = "0022_scrub_b3_previews"
down_revision = "0021_zone_b_lineage_and_b3"

_SENSITIVE = re.compile(
    r"(?i)(?:^|[_.-])(?:password|passwd|pwd|secret|token|api_key|apikey|access_key|"
    r"secret_key|x-agent-key|authorization)(?:_|$)"
)
_SET = re.compile(r"(?i)^SET\s+([\w.]+)\s*=\s*(.+)$")


def _masked(value):
    digest = hashlib.sha256(f"b3-redact-v1:{value}".encode()).hexdigest()
    return f"<REDACTED:{digest[:8]}>"


def _sensitive(key, value):
    return _SENSITIVE.search(key) or re.fullmatch(
        r"[^\s@]+@[^\s@]+|\d{11,}|\d{17}[Xx]|(?:sk-|ghp_|ak_)[A-Za-z0-9]{8,}", value
    )


def _collect(row):
    values = set()
    for key, value in json.loads(row.resolved_variables_json).items():
        if _sensitive(key, value):
            values.add(value)
    for stmt in json.loads(row.b3_statements_json):
        for macro in stmt.get("macros", []):
            match = _SET.match(macro)
            if match:
                value = match[2].strip().strip("'\"")
                if _sensitive(match[1], value):
                    values.add(value)
    for item in json.loads(row.unresolved_variables_json):
        if item.startswith(("$(", "`")) and not re.fullmatch(r"`[\w.]+`", item):
            values.add(item)
    return {v for v in values if v and not re.fullmatch(r"<REDACTED:[\da-f]{8}>", v)}


def _scrub(value, pattern):
    if isinstance(value, dict):
        # Keep structural IDs, status enums and hashes unchanged even if a short
        # secret happens to match a field value.
        structural = {
            "task_identity_key",
            "source_system",
            "task_id",
            "version_id",
            "statement_index",
            "parse_status",
            "task_type",
            "dialect",
            "extractor",
            "code",
            "severity",
            "ast_hash",
            "etl_ast_hash",
            "edge_level",
            "evidence_source",
            "layer",
        }
        return {key: v if key in structural else _scrub(v, pattern) for key, v in value.items()}
    if isinstance(value, list):
        return [_scrub(v, pattern) for v in value]
    if isinstance(value, str):
        return pattern.sub(lambda m: _masked(m[0]), value)
    return value


def upgrade():
    db = op.get_bind()
    meta = sa.MetaData()
    tasks, tables, edges = [
        sa.Table(name, meta, autoload_with=db)
        for name in ("zone_b_task_snapshots", "zone_b_table_snapshots", "zone_b_lineage_edges")
    ]
    for batch in db.scalars(sa.select(tasks.c.batch_id).distinct()).all():
        values = set()
        for row in db.execute(sa.select(tasks).where(tasks.c.batch_id == batch)):
            values.update(_collect(row))
        if not values:
            continue
        # Replace whole short tokens only, never arbitrary substrings of SQL keywords.
        pattern = re.compile(
            "|".join(
                re.escape(v) if len(v) >= 6 else r"(?<!\w)" + re.escape(v) + r"(?!\w)"
                for v in sorted(values, key=len, reverse=True)
            )
        )
        for table, cols in (
            (
                tasks,
                [
                    "resolved_variables_json",
                    "unresolved_variables_json",
                    "b3_statements_json",
                    "b3_redacted_sql",
                    "diagnostics_json",
                    "temp_views_json",
                ],
            ),
            (tables, ["b3_etl_sql", "b2_lineage_json", "lineage_diagnostics_json"]),
            (edges, ["expression_redacted", "resolution_warning"]),
        ):
            pk = next(iter(table.primary_key))
            query = sa.select(pk, *(table.c[k] for k in cols)).where(table.c.batch_id == batch)
            for row in db.execute(query).mappings():
                updates = {}
                for k in cols:
                    if not row[k]:
                        continue
                    structured = k.endswith("_json")
                    original = json.loads(row[k]) if structured else row[k]
                    clean = _scrub(original, pattern)
                    if clean != original:
                        updates[k] = json.dumps(clean, ensure_ascii=False) if structured else clean
                if updates:
                    db.execute(table.update().where(pk == row[pk]).values(**updates))


def downgrade():
    """Sanitized data must stay sanitized across schema downgrades."""
