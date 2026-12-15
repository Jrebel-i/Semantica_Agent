"""Deterministic header-mapped B1 table parser, policy evaluator, and diff builder."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import yaml


def _row_matches_scope(catalog_name: str, database_name: str, whitelist: Sequence[str]) -> bool:
    cat = catalog_name.strip()
    db = database_name.strip()
    if not cat or not db:
        return False
    return cat in whitelist or f"{cat}.{db}" in whitelist


PARTITION_SEQ_THRESHOLD = 10001
_TEMP_TABLE_RE = re.compile(r"^(?:tmp|temp|stg|bak)_|_(?:tmp|temp|bak)$", re.IGNORECASE)

_HEADER_ALIASES: dict[str, str] = {
    "table_id": "table_id",
    "catalog": "catalog_name",
    "catalog_name": "catalog_name",
    "database": "database_name",
    "db_name": "database_name",
    "database_name": "database_name",
    "schema_name": "database_name",
    "table": "table_name",
    "tbl_name": "table_name",
    "table_name": "table_name",
    "table_fqn": "table_fqn",
    "fqn": "table_fqn",
    "table_comment": "table_comment",
    "tbl_comment": "table_comment",
    "table_layer": "table_layer",
    "layer": "table_layer",
    "partition_column_list": "partition_column_list",
    "partition_columns": "partition_column_list",
    "output_task_id": "output_task_id",
    "column": "column_name",
    "col_name": "column_name",
    "column_name": "column_name",
    "data_type": "data_type",
    "column_type": "data_type",
    "type": "data_type",
    "column_comment": "column_comment",
    "col_comment": "column_comment",
    "column_business_comment": "column_business_comment",
    "business_comment": "column_business_comment",
    "seq_no": "seq_no",
    "column_seq": "seq_no",
    "ordinal_position": "seq_no",
    "is_nullable": "is_nullable",
    "nullable": "is_nullable",
    "query_policy": "query_policy",
    "is_queryable": "is_queryable",
    "grain": "grain",
    "grain_columns": "grain",
    "candidate_relationships": "candidate_relationships",
}


@dataclass(frozen=True, slots=True)
class ParsedZoneBTable:
    """Canonical parsed single-table metadata, policy, diffs, diagnostics, and B1 YAML."""

    catalog_name: str
    database_name: str
    table_name: str
    table_fqn: str
    table_layer: str
    table_comment: str
    output_task_id: str | None
    query_policy: str
    policy_reason: str
    policy_evidence: list[str]
    columns: list[dict[str, Any]]
    partition_columns: list[str]
    unknown_seq_columns: list[str]
    grain_candidates: list[str]
    field_diffs: list[dict[str, Any]]
    diagnostics: list[dict[str, Any]]
    cross_table_candidates: list[dict[str, Any]]
    b1_ossie_yaml: str
    b1_sha256: str
    schema_core_hash: str
    schema_meta_hash: str


def _canonical_header_key(raw_col: str) -> str:
    cleaned = str(raw_col).strip().lower()
    return _HEADER_ALIASES.get(cleaned, cleaned)


def map_tabular_rows_by_headers(
    columns: Sequence[str],
    rows: Sequence[Sequence[Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Map positional table rows using column header names, diagnosing short rows safely."""
    norm_headers = [_canonical_header_key(c) for c in columns]
    mapped_rows: list[dict[str, Any]] = []
    diagnostics: list[dict[str, Any]] = []

    for row_idx, row in enumerate(rows):
        row_seq = list(row)
        if len(row_seq) < len(norm_headers):
            diagnostics.append(
                {
                    "code": "SHORT_ROW_DETECTED",
                    "severity": "warning",
                    "message": (
                        f"Row {row_idx} has {len(row_seq)} values for {len(norm_headers)} headers; "
                        "trailing fields left unset"
                    ),
                    "row_index": row_idx,
                }
            )
        obj: dict[str, Any] = {}
        for idx, hdr in enumerate(norm_headers):
            if idx < len(row_seq):
                obj[hdr] = row_seq[idx]
        mapped_rows.append(obj)
    return mapped_rows, diagnostics


def normalize_table_coordinates(
    catalog_name: str,
    database_name: str,
    table_name: str,
) -> tuple[str, str, str, str, bool]:
    """Normalize `(catalog, db, table, table_fqn, already_qualified)` without double-prefixing."""
    cat = str(catalog_name or "").strip()
    db = str(database_name or "").strip()
    tbl = str(table_name or "").strip()
    already_qualified = False

    parts = [p.strip() for p in tbl.split(".") if p.strip()]
    if len(parts) >= 3:
        already_qualified = True
        if not cat:
            cat = parts[0]
        if not db:
            db = parts[1]
        tbl_short = parts[-1]
        fqn = f"{cat}.{db}.{tbl_short}" if (cat and db) else ".".join(parts[:3])
        return cat, db, tbl_short, fqn, already_qualified
    if len(parts) == 2:
        already_qualified = True
        if not db:
            db = parts[0]
        tbl_short = parts[1]
        fqn = f"{cat}.{db}.{tbl_short}" if cat else f"{db}.{tbl_short}"
        return cat, db, tbl_short, fqn, already_qualified

    fqn = f"{cat}.{db}.{tbl}" if (cat and db and tbl) else tbl
    return cat, db, tbl, fqn, already_qualified


def evaluate_table_query_policy(
    *,
    catalog_name: str,
    database_name: str,
    table_name: str,
    table_layer: str,
    whitelist: Sequence[str],
    explicit_policy: str | None = None,
    is_queryable_flag: bool | None = None,
) -> tuple[str, str, list[str], list[dict[str, Any]]]:
    """Evaluate `queryable` vs `lineage_only`; name patterns may ONLY downgrade, never grant."""
    evidence: list[str] = []
    diagnostics: list[dict[str, Any]] = []

    norm_explicit = (explicit_policy or "").strip().lower()
    if norm_explicit == "lineage_only" or is_queryable_flag is False:
        evidence.append("policy:explicit_lineage_only")
        if _TEMP_TABLE_RE.search(table_name):
            evidence.append("name_rule:temp_or_staging")
        return (
            "lineage_only",
            "Explicit snapshot policy restricts table to lineage_only; name rules cannot override",
            evidence,
            diagnostics,
        )

    in_scope = bool(
        catalog_name
        and database_name
        and _row_matches_scope(catalog_name, database_name, whitelist)
    )
    if not in_scope:
        evidence.append("scope:outside_authorized_whitelist")
        diagnostics.append(
            {
                "code": "LINEAGE_ONLY_OUT_OF_SCOPE",
                "severity": "warning",
                "message": (
                    f"Table '{catalog_name}.{database_name}.{table_name}' is outside project "
                    "whitelist; restricted to lineage_only"
                ),
            }
        )
        return (
            "lineage_only",
            "Table is outside authorized catalog.database whitelist",
            evidence,
            diagnostics,
        )

    if _TEMP_TABLE_RE.search(table_name):
        evidence.append("name_rule:temp_or_staging")
        diagnostics.append(
            {
                "code": "LINEAGE_ONLY_DOWNGRADED_BY_NAME_RULE",
                "severity": "info",
                "message": (
                    f"Temporary/staging naming pattern on '{table_name}' downgraded table to "
                    "lineage_only"
                ),
            }
        )
        return (
            "lineage_only",
            "Downgraded to lineage_only by temporary/staging naming rule",
            evidence,
            diagnostics,
        )

    evidence.append("scope:authorized_whitelist")
    if norm_explicit == "queryable" or is_queryable_flag is True:
        evidence.append("policy:explicit_queryable")
        reason = "Authorized within project scope and explicitly permitted for read-only queries"
    else:
        layer_tag = table_layer.strip().upper() or "UNSPECIFIED"
        evidence.append(f"layer:{layer_tag}")
        reason = (
            "Authorized within project catalog whitelist with no restrictive name or policy denial"
        )

    return "queryable", reason, evidence, diagnostics


def _normalize_row_dict(raw: dict[str, Any]) -> dict[str, Any]:
    return {_canonical_header_key(k): v for k, v in raw.items()}


def _parse_str_list(raw: object) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, list):
        return [str(item).strip() for item in raw if str(item).strip()]
    if isinstance(raw, str):
        cleaned = raw.strip()
        if not cleaned:
            return []
        if cleaned.startswith("["):
            try:
                loaded = json.loads(cleaned)
                if isinstance(loaded, list):
                    return [str(x).strip() for x in loaded if str(x).strip()]
            except Exception:
                pass
        return [part.strip() for part in cleaned.split(",") if part.strip()]
    return []


def _parse_bool(raw: object, default: bool = True) -> bool:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, int):
        return raw != 0
    if isinstance(raw, str):
        lower = raw.strip().lower()
        if lower in {"false", "0", "no", "n"}:
            return False
        if lower in {"true", "1", "yes", "y"}:
            return True
    return default


def _parse_seq_no(raw: object) -> tuple[int | None, str]:
    """Parse integer `seq_no` strictly; missing/non-int/bool/negative returns `(None, reason)`."""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None, "missing"
    if isinstance(raw, bool):
        return None, "invalid_bool"
    if isinstance(raw, int):
        return (raw, "ok") if raw >= 0 else (None, "negative")
    if isinstance(raw, str):
        stripped = raw.strip()
        try:
            parsed = int(stripped)
            return (parsed, "ok") if parsed >= 0 else (None, "negative")
        except ValueError:
            return None, "non_integer"
    return None, "unsupported_type"


def _compute_field_diffs(
    *,
    columns: list[dict[str, Any]],
    prev_table: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    if not prev_table:
        return []
    prev_cols_raw = prev_table.get("columns") or []
    prev_by_name = {
        str(c["column_name"]): c
        for c in prev_cols_raw
        if isinstance(c, dict) and isinstance(c.get("column_name"), str)
    }
    cur_by_name = {str(c["column_name"]): c for c in columns}
    diffs: list[dict[str, Any]] = []

    for col_name in sorted(cur_by_name):
        cur = cur_by_name[col_name]
        prev = prev_by_name.get(col_name)
        if prev is None:
            diffs.append(
                {
                    "column_name": col_name,
                    "diff_kind": "added",
                    "before": None,
                    "after": {
                        "data_type": cur["data_type"],
                        "partition_status": cur["partition_status"],
                        "comment": cur["comment"],
                    },
                }
            )
            continue
        if prev.get("data_type") != cur["data_type"]:
            diffs.append(
                {
                    "column_name": col_name,
                    "diff_kind": "type_changed",
                    "before": {"data_type": prev.get("data_type")},
                    "after": {"data_type": cur["data_type"]},
                }
            )
        if prev.get("partition_status") != cur["partition_status"]:
            diffs.append(
                {
                    "column_name": col_name,
                    "diff_kind": "partition_changed",
                    "before": {"partition_status": prev.get("partition_status")},
                    "after": {"partition_status": cur["partition_status"]},
                }
            )
        if (prev.get("comment") or "") != (cur.get("comment") or ""):
            diffs.append(
                {
                    "column_name": col_name,
                    "diff_kind": "comment_changed",
                    "before": {"comment": prev.get("comment") or ""},
                    "after": {"comment": cur.get("comment") or ""},
                }
            )

    for col_name in sorted(prev_by_name):
        if col_name not in cur_by_name:
            prev = prev_by_name[col_name]
            diffs.append(
                {
                    "column_name": col_name,
                    "diff_kind": "removed",
                    "before": {
                        "data_type": prev.get("data_type"),
                        "partition_status": prev.get("partition_status"),
                        "comment": prev.get("comment") or "",
                    },
                    "after": None,
                }
            )
    return diffs


def _inline_values(row, approved_source):
    """Accept complete, explicitly authorized metadata records only, never infer pairs."""
    records = row.get("inline_enum_values")
    if (
        not approved_source
        or row.get("dim_index_source") != approved_source
        or not isinstance(records, list)
        or len(records) > 100
    ):
        return {}
    values = {}
    for record in records:
        if not isinstance(record, dict) or set(record) != {"physical_value", "display_label"}:
            return {}
        code, label = record["physical_value"], record["display_label"]
        if not all(
            isinstance(v, str) and v.strip() and len(v) <= 192 and "\x00" not in v
            for v in (code, label)
        ):
            return {}
        if values.setdefault(code, label) != label:
            return {}
    if not values:
        return {}
    return dict(
        inline_enum_values=[
            dict(physical_value=k, display_label=v) for k, v in sorted(values.items())
        ]
    )


def b1_column(c):
    return {
        "name": c["column_name"],
        **{k: c[k] for k in ("data_type", "seq_no", "is_nullable", "partition_status", "comment")},
        **({"inline_enum_values": c["inline_enum_values"]} if c.get("inline_enum_values") else {}),
    }


def parse_zone_b_tables(
    *,
    raw_rows: Sequence[dict[str, Any]],
    approved_dim_source: str | None = None,
    whitelist: Sequence[str],
    previous_tables_by_fqn: dict[str, dict[str, Any]] | None = None,
    header_diagnostics: Sequence[dict[str, Any]] = (),
) -> list[ParsedZoneBTable]:
    """Parse table/column export rows deterministically into single-table B1 snapshots."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for raw in raw_rows:
        norm = _normalize_row_dict(raw)
        cat, db, tbl, fqn, _qualified = normalize_table_coordinates(
            str(norm.get("catalog_name") or ""),
            str(norm.get("database_name") or ""),
            str(norm.get("table_fqn") or norm.get("table_name") or ""),
        )
        if not fqn:
            continue
        grouped.setdefault(fqn, []).append(norm)

    parsed_tables: list[ParsedZoneBTable] = []
    prev_map = previous_tables_by_fqn or {}

    for fqn in sorted(grouped):
        rows = grouped[fqn]
        first = rows[0]
        cat, db, tbl_short, norm_fqn, already_qualified = normalize_table_coordinates(
            str(first.get("catalog_name") or ""),
            str(first.get("database_name") or ""),
            str(first.get("table_fqn") or first.get("table_name") or ""),
        )
        table_layer = str(first.get("table_layer") or "").strip()
        table_comment = str(first.get("table_comment") or "").strip()
        output_task_id = (
            str(first["output_task_id"]).strip()
            if first.get("output_task_id") not in (None, "")
            else None
        )
        explicit_partitions: set[str] = set()
        grain_candidates: list[str] = []
        cross_candidates: list[dict[str, Any]] = []
        diagnostics: list[dict[str, Any]] = list(header_diagnostics)

        if already_qualified:
            diagnostics.append(
                {
                    "code": "FQN_ALREADY_QUALIFIED_NORMALIZED",
                    "severity": "info",
                    "message": (
                        f"Table name arrived pre-qualified; normalized cleanly to '{norm_fqn}' "
                        "without double-prefixing"
                    ),
                }
            )

        explicit_policy: str | None = None
        is_queryable_flag: bool | None = None
        for r in rows:
            explicit_partitions.update(_parse_str_list(r.get("partition_column_list")))
            for g in _parse_str_list(r.get("grain")):
                if g not in grain_candidates:
                    grain_candidates.append(g)
            if explicit_policy is None and isinstance(r.get("query_policy"), str):
                explicit_policy = r["query_policy"]
            if is_queryable_flag is None and r.get("is_queryable") is not None:
                is_queryable_flag = _parse_bool(r.get("is_queryable"), default=True)
            cand_raw = r.get("candidate_relationships")
            if isinstance(cand_raw, list):
                for entry in cand_raw:
                    if isinstance(entry, dict):
                        cross_candidates.append(
                            {
                                **entry,
                                "uniqueness_proven": False,
                                "verification_owner": "S06",
                                "note": (
                                    "ETL edges and sample overlap cannot prove join key uniqueness"
                                ),
                            }
                        )

        policy, policy_reason, policy_evidence, policy_diags = evaluate_table_query_policy(
            catalog_name=cat,
            database_name=db,
            table_name=tbl_short,
            table_layer=table_layer,
            whitelist=whitelist,
            explicit_policy=explicit_policy,
            is_queryable_flag=is_queryable_flag,
        )
        diagnostics.extend(policy_diags)

        columns_by_name: dict[str, dict[str, Any]] = {}
        partition_columns: list[str] = []
        unknown_seq_columns: list[str] = []

        for r in rows:
            col_name = str(r.get("column_name") or "").strip()
            if not col_name:
                continue
            col_comment_raw = str(r.get("column_comment") or "").strip()
            biz_comment_raw = str(r.get("column_business_comment") or "").strip()
            comment = col_comment_raw or biz_comment_raw
            comment_source = (
                "column_comment"
                if col_comment_raw
                else ("column_business_comment" if biz_comment_raw else "none")
            )
            data_type = str(r.get("data_type") or "unknown").strip() or "unknown"
            is_nullable = _parse_bool(r.get("is_nullable"), default=True)
            seq_val, seq_state = _parse_seq_no(r.get("seq_no"))

            if seq_val is None:
                if col_name in explicit_partitions:
                    part_status = "partition"
                    is_part = True
                    diagnostics.append(
                        {
                            "code": "SEQ_NO_MISSING_OR_INVALID",
                            "severity": "warning",
                            "column_name": col_name,
                            "message": (
                                f"Column '{col_name}' has {seq_state} seq_no but is listed in "
                                "partition_column_list"
                            ),
                        }
                    )
                else:
                    part_status = "unknown"
                    is_part = False
                    if col_name not in unknown_seq_columns:
                        unknown_seq_columns.append(col_name)
                    diagnostics.append(
                        {
                            "code": "PARTITION_UNKNOWN_FROM_SEQ",
                            "severity": "warning",
                            "column_name": col_name,
                            "message": (
                                f"Column '{col_name}' has {seq_state} seq_no; marked partition "
                                "status as 'unknown' rather than assuming non-partition"
                            ),
                        }
                    )
            elif col_name in explicit_partitions or seq_val >= PARTITION_SEQ_THRESHOLD:
                part_status = "partition"
                is_part = True
            else:
                part_status = "non_partition"
                is_part = False

            if is_part and col_name not in partition_columns:
                partition_columns.append(col_name)

            columns_by_name[col_name] = {
                "column_name": col_name,
                "data_type": data_type,
                "seq_no": seq_val,
                "is_nullable": is_nullable,
                "is_partition": is_part,
                "partition_status": part_status,
                "comment": comment,
                "comment_source": comment_source,
                "column_comment": col_comment_raw,
                "column_business_comment": biz_comment_raw,
                **_inline_values(r, approved_dim_source if policy == "queryable" else None),
            }

        sorted_columns = sorted(
            columns_by_name.values(),
            key=lambda c: (
                0 if c["seq_no"] is not None else 1,
                c["seq_no"] if c["seq_no"] is not None else 0,
                c["column_name"],
            ),
        )
        partition_columns_sorted = [
            c["column_name"] for c in sorted_columns if c["partition_status"] == "partition"
        ]
        unknown_seq_sorted = [
            c["column_name"] for c in sorted_columns if c["partition_status"] == "unknown"
        ]

        # Single-table B1 YAML omits cross-table relationships by contract; cross-table
        # candidates stay strictly outside B1 inside the snapshot manifest for S06 review.
        b1_doc: dict[str, Any] = {
            "layer": "zone_b_b1",
            "schema_version": 1,
            "table_fqn": norm_fqn,
            "catalog": cat,
            "database": db,
            "table": tbl_short,
            "table_layer": table_layer,
            "table_comment": table_comment,
            "query_policy": policy,
            "policy_reason": policy_reason,
            "partition_columns": partition_columns_sorted,
            "unknown_seq_columns": unknown_seq_sorted,
            "grain_candidates": grain_candidates,
            "join_key_uniqueness_proven": False,
            "columns": [b1_column(c) for c in sorted_columns],
        }
        # Keep declared key order. Grain hints alone never prove uniqueness.
        primary_key = next(
            (_parse_str_list(r["primary_key"]) for r in rows if r.get("primary_key")), []
        )
        if primary_key:
            b1_doc["primary_key"] = primary_key
        b1_yaml = yaml.safe_dump(
            b1_doc,
            sort_keys=False,
            allow_unicode=True,
            default_flow_style=False,
            width=120,
        )
        b1_sha = hashlib.sha256(b1_yaml.encode("utf-8")).hexdigest()

        core_payload = {
            "table_fqn": norm_fqn,
            "grain_candidates": grain_candidates,
            "columns": [
                {
                    "name": c["column_name"],
                    "data_type": c["data_type"],
                    "seq_no": c["seq_no"],
                    "is_nullable": c["is_nullable"],
                    "partition_status": c["partition_status"],
                }
                for c in sorted_columns
            ],
        }
        if primary_key:
            core_payload["primary_key"] = primary_key
        schema_core_hash = hashlib.sha256(
            json.dumps(core_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()

        meta_payload = {
            "table_layer": table_layer,
            "table_comment": table_comment,
            "query_policy": policy,
            "columns": [
                {
                    k: v
                    for k, v in b1_column(c).items()
                    if k in {"name", "comment", "inline_enum_values"}
                }
                for c in sorted_columns
            ],
        }
        schema_meta_hash = hashlib.sha256(
            json.dumps(meta_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()

        field_diffs = _compute_field_diffs(
            columns=sorted_columns,
            prev_table=prev_map.get(norm_fqn),
        )

        parsed_tables.append(
            ParsedZoneBTable(
                catalog_name=cat,
                database_name=db,
                table_name=tbl_short,
                table_fqn=norm_fqn,
                table_layer=table_layer,
                table_comment=table_comment,
                output_task_id=output_task_id,
                query_policy=policy,
                policy_reason=policy_reason,
                policy_evidence=policy_evidence,
                columns=sorted_columns,
                partition_columns=partition_columns_sorted,
                unknown_seq_columns=unknown_seq_sorted,
                grain_candidates=grain_candidates,
                field_diffs=field_diffs,
                diagnostics=diagnostics,
                cross_table_candidates=cross_candidates,
                b1_ossie_yaml=b1_yaml,
                b1_sha256=b1_sha,
                schema_core_hash=schema_core_hash,
                schema_meta_hash=schema_meta_hash,
            )
        )

    return parsed_tables
