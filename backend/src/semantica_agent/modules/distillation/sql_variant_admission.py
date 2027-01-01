"""Read-only proof and admission for SQL-derived metric variants.

This module deliberately stops at an in-memory proof result.  It does not create
or modify Zone B rows, Ossie documents, or Zone C assets.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from enum import StrEnum
from functools import cached_property
from itertools import pairwise
from typing import Any, Self

import sqlglot
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session
from sqlglot import exp

from semantica_agent.modules.builds.delivery_identity import matches_snapshot
from semantica_agent.modules.builds.models import Build, CurrentRelease
from semantica_agent.modules.semantics.native import Invalid
from semantica_agent.modules.semantics.physical_contracts import read_schema
from semantica_agent.modules.semantics.scoped import _check_dataset_expression
from semantica_agent.modules.semantics.scoped import predicate as scoped_predicate
from semantica_agent.modules.warehouse.models import DtbPullBatch, DtbPullConfig, ZoneBTableSnapshot

from .filter_facts import FilterFact
from .formula_syntax import (
    aggregate_operands,
    executable_dataset_operands,
    expression_tokens,
    split_top_level_assignment,
)

_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SLUG_PART = re.compile(r"[^a-z0-9]+")


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class SqlVariantEvidence(_StrictModel):
    """Physical evidence assembled from a verified SQL-variant extraction."""

    domain: str = Field(min_length=1)
    metric_name: str = Field(min_length=1)
    formula: str = Field(min_length=1)
    source_table: str = ""
    source_tables: list[str] = Field(default_factory=list)
    required_filters: list[str] = Field(default_factory=list)
    filter_predicates: list[str] = Field(default_factory=list)
    filter_facts: list[FilterFact] = Field(default_factory=list)
    dimension_columns: list[str] = Field(default_factory=list)
    dimensions: list[str] = Field(default_factory=list)
    grain_columns: list[str] = Field(default_factory=list)
    explanatory_notes: list[str] = Field(default_factory=list)
    logical_field_map: dict[str, str] = Field(default_factory=dict)

    def business_context(self):
        """Compare evidence independently of source coordinates and duplicate rows."""
        return self.model_dump(exclude={"filter_facts"}), sorted(
            {
                (fact.fact_id, fact.predicate, fact.kind, fact.substantive_notes)
                for fact in self.filter_facts
            }
        )

    @model_validator(mode="after")
    def normalize_sources(self) -> Self:
        sources = [self.source_table, *self.source_tables]
        self.source_tables = list(
            dict.fromkeys(source.strip() for source in sources if source.strip())
        )
        self.source_table = self.source_tables[0] if self.source_tables else ""
        self.filter_predicates = list(
            dict.fromkeys([*self.required_filters, *self.filter_predicates])
        )
        self.dimension_columns = list(dict.fromkeys([*self.dimension_columns, *self.dimensions]))
        return self


class _Pinned(_StrictModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    def model_copy(self, *, update: Mapping[str, Any] | None = None, deep: bool = False) -> Self:
        # Derived lookups belong to this snapshot, even when copying a warmed model.
        copied = super().model_copy(update=update, deep=deep)
        copied.__dict__.pop("_lookup", None)
        return copied


class PinnedTableProof(_Pinned):
    """A normalized, queryable table schema from one exact B snapshot."""

    # Snapshot-only evidence. A copied proof with a different pin cannot reuse it.
    _labels: tuple[tuple[str | None, str, str, str, str], ...] = PrivateAttr(default=())
    _column_types: tuple[tuple[str | None, str, str, str, str], ...] = PrivateAttr(default=())
    _partition_proof: tuple[str, str, str, str] | None = PrivateAttr(default=None)
    _partition_claims: frozenset[str] = PrivateAttr(default=frozenset())

    def has_column_labels(self) -> bool:
        pin = (self.project_id, self.snapshot_ref, self.table_fqn)
        return any(
            entry[:3] == pin and self._lookup.get(entry[3]) is not None for entry in self._labels
        )

    def unique_partition_column(self) -> str | None:
        if len(self.partition_columns) != 1:
            return None
        name = self.partition_columns[0]
        if self._partition_proof != (self.project_id, self.snapshot_ref, self.table_fqn, name):
            return None
        return name if self.columns.count(name) == 1 else None

    def has_partition_label_conflict(self, column_name: str) -> bool:
        return bool(self._partition_claims - {column_name.casefold()})

    def column_label(self, field: str) -> str | None:
        return self._column_value(field, self._labels)

    def column_type(self, field: str) -> str | None:
        return self._column_value(field, self._column_types)

    def _column_value(self, field, entries) -> str | None:
        key = (self.project_id, self.snapshot_ref, self.table_fqn, field.casefold())
        if self._lookup.get(key[-1]) is None:
            return None
        return next((item[-1] for item in entries if item[:-1] == key), None)

    table_fqn: str = Field(min_length=1)
    raw_table_fqn: str = Field(min_length=1)
    columns: tuple[str, ...] = Field(default_factory=tuple)
    raw_columns: tuple[str, ...] = Field(default_factory=tuple)
    partition_columns: tuple[str, ...] = Field(default_factory=tuple)
    grain_candidates: tuple[tuple[str, ...], ...] = Field(default_factory=tuple)
    query_policy: str = "queryable"
    snapshot_ref: str | None = None
    project_id: str | None = None

    @model_validator(mode="before")
    @classmethod
    def coerce_collections(cls, values: Any) -> Any:
        if not isinstance(values, Mapping):
            return values
        data = dict(values)
        data.setdefault("raw_table_fqn", data.get("table_fqn"))
        data["columns"] = tuple(data.get("columns") or ())
        data["raw_columns"] = tuple(data.get("raw_columns") or data["columns"])
        data["partition_columns"] = tuple(data.get("partition_columns") or ())
        data["grain_candidates"] = tuple(
            tuple(candidate) for candidate in (data.get("grain_candidates") or ())
        )
        return data

    @model_validator(mode="after")
    def normalize_schema(self) -> Self:
        object.__setattr__(self, "table_fqn", _normalize_fqn(self.table_fqn))
        if self.raw_table_fqn.casefold() != self.table_fqn:
            raise ValueError("raw table name must match the pinned schema")
        for field in ("columns", "partition_columns"):
            names = tuple(_normalize_identifier(c, self.table_fqn) for c in getattr(self, field))
            if not all(map(_IDENTIFIER.fullmatch, names)):
                raise ValueError(f"invalid pinned {field}")
            object.__setattr__(self, field, names)
        # Raw names are emitted as SQL fields, so only their casing may differ.
        if tuple(map(str.casefold, self.raw_columns)) != self.columns:
            raise ValueError("raw column names must match the pinned schema")
        object.__setattr__(
            self,
            "grain_candidates",
            tuple(
                tuple(_normalize_identifier(column, self.table_fqn) for column in candidate)
                for candidate in self.grain_candidates
            ),
        )
        return self

    @cached_property
    def _lookup(self) -> dict[str, str | None]:
        names = {}
        for key, exact in zip(self.columns, self.raw_columns, strict=True):
            names[key] = None if key in names else exact
        return names

    def check_filter_field(self, field: str) -> None:
        qualifier, _, name = field.rpartition(".")
        if qualifier and not _qualifier_matches(qualifier, self.table_fqn):
            raise ValueError("filter field belongs to another table")
        self.exact_column_name(name.strip('"`'))

    def exact_column_name(self, physical: str) -> str:
        exact = self._lookup.get(_normalize_identifier(physical))
        if exact is None:
            raise ValueError("physical column must resolve uniquely")
        return exact


class PinnedZoneBCatalog(_Pinned):
    """An immutable in-memory view of queryable tables at one imported snapshot."""

    b_snapshot_ref: str = Field(min_length=1)
    snapshot_status: str = "imported"
    excluded_tables: tuple[str, ...] = ()
    tables: tuple[PinnedTableProof, ...] = Field(default_factory=tuple)
    project_id: str | None = None

    @model_validator(mode="before")
    @classmethod
    def coerce_tables(cls, values: Any) -> Any:
        if not isinstance(values, Mapping):
            return values
        data = dict(values)
        data["tables"] = tuple(data.get("tables") or ())
        return data

    @model_validator(mode="after")
    def check_pin(self) -> Self:
        if self.snapshot_status != "imported":
            raise ValueError("PinnedZoneBCatalog requires an imported snapshot")
        if any(table.query_policy != "queryable" for table in self.tables):
            raise ValueError("PinnedZoneBCatalog only accepts queryable tables")
        if any(
            table.snapshot_ref is not None and table.snapshot_ref != self.b_snapshot_ref
            for table in self.tables
        ):
            raise ValueError("PinnedZoneBCatalog table snapshot does not match the catalog pin")
        if self.project_id is not None and any(
            table.project_id != self.project_id for table in self.tables
        ):
            raise ValueError("PinnedZoneBCatalog table project does not match the catalog project")
        return self

    @classmethod
    def from_tables(
        cls,
        tables: Iterable[PinnedTableProof | Mapping[str, Any] | ZoneBTableSnapshot],
        *,
        b_snapshot_ref: str,
        snapshot_status: str = "imported",
        project_id: str | None = None,
    ) -> Self:
        """Build a catalog without touching a database or the latest-success pointer."""
        normalized = []
        excluded = []
        for raw in tables:
            row_project = _row_value(raw, "project_id")
            if project_id is not None and row_project not in (None, project_id):
                continue
            row_snapshot = _row_value(raw, "snapshot_ref", "batch_id")
            if row_snapshot is not None and str(row_snapshot) != b_snapshot_ref:
                continue
            if _row_value(raw, "snapshot_status") not in (None, "imported"):
                continue
            if _row_value(raw, "query_policy") not in (None, "queryable"):
                excluded.append(_normalize_fqn(_row_value(raw, "table_fqn")))
                continue
            normalized.append(_table_from_row(raw, b_snapshot_ref, project_id=project_id))
        return cls(
            excluded_tables=tuple(excluded),
            b_snapshot_ref=b_snapshot_ref,
            snapshot_status=snapshot_status,
            tables=normalized,
            project_id=project_id,
        )

    @classmethod
    def from_session(
        cls,
        db: Session,
        project_id: str,
        b_snapshot_ref: str,
        *,
        actor_user_id: str | None = None,
        grain_permission: str = "distill:manage",
    ) -> Self:
        """Load only the requested imported batch and project, with no writes."""
        with db.no_autoflush:
            batch_row = db.execute(
                select(
                    DtbPullBatch.batch_id,
                    DtbPullBatch.snapshot_status,
                    DtbPullBatch.scope_hash,
                ).where(
                    DtbPullBatch.project_id == project_id,
                    DtbPullBatch.batch_id == b_snapshot_ref,
                    DtbPullBatch.snapshot_status == "imported",
                )
            ).first()
            if batch_row is None:
                raise ValueError("the requested B snapshot is not imported")
            _, snapshot_status, batch_scope_hash = batch_row

            from ..warehouse.publication import latest_delivered_batch

            release_id = db.scalar(
                select(CurrentRelease.release_id).where(CurrentRelease.project_id == project_id)
            )
            if release_id is not None:
                published_row = db.execute(
                    select(Build.b_version).where(
                        Build.project_id == project_id,
                        Build.release_id == release_id,
                        Build.stage == "published",
                    )
                ).first()
                if published_row is not None and not matches_snapshot(
                    db, project_id, published_row[0], b_snapshot_ref, release_id=release_id
                ):
                    raise ValueError("the requested B snapshot is stale")

            config_row = db.execute(
                select(
                    DtbPullConfig.baseline_pending,
                    DtbPullConfig.scope_hash,
                    DtbPullConfig.approved_scope_hash,
                ).where(DtbPullConfig.project_id == project_id)
            ).first()
            if config_row is not None:
                baseline_pending, config_scope_hash, approved_scope_hash = config_row
                if (
                    baseline_pending
                    or config_scope_hash != batch_scope_hash
                    or approved_scope_hash != config_scope_hash
                ):
                    raise ValueError(
                        "the requested B snapshot does not match the current DTB baseline"
                    )

            # The delivery selector also filters by scope. Report a baseline mismatch first.
            latest = latest_delivered_batch(db, project_id)
            if (
                not latest
                or latest.scope_hash != batch_scope_hash
                or not matches_snapshot(
                    db, project_id, b_snapshot_ref, latest.batch_id, release_id=release_id
                )
            ):
                raise ValueError("the requested B snapshot is stale")

            rows = (
                db.execute(
                    select(
                        ZoneBTableSnapshot.table_fqn,
                        ZoneBTableSnapshot.columns_json,
                        ZoneBTableSnapshot.partition_columns_json,
                        ZoneBTableSnapshot.schema_core_hash,
                        ZoneBTableSnapshot.grain_candidates_json,
                        ZoneBTableSnapshot.query_policy,
                        ZoneBTableSnapshot.project_id,
                        ZoneBTableSnapshot.batch_id,
                    )
                    .where(
                        ZoneBTableSnapshot.project_id == project_id,
                        ZoneBTableSnapshot.batch_id == b_snapshot_ref,
                    )
                    .order_by(ZoneBTableSnapshot.table_fqn)
                )
                .mappings()
                .all()
            )
            from ..warehouse.grain import load_grain_declarations, resolve_grain_proof

            missing = [
                r["table_fqn"]
                for r in rows
                if r["query_policy"] == "queryable" and json.loads(r["grain_candidates_json"]) == []
            ]
            declarations = load_grain_declarations(
                db,
                project_id,
                b_snapshot_ref,
                batch_scope_hash,
                missing,
                actor_user_id=actor_user_id,
                permission=grain_permission,
            )
            effective = []
            for row in rows:
                raw = json.loads(row["grain_candidates_json"])
                if raw == [] and row["query_policy"] == "queryable":
                    proof = resolve_grain_proof(
                        db,
                        project_id=project_id,
                        batch_id=b_snapshot_ref,
                        scope_hash=batch_scope_hash,
                        schema_core_hash=row["schema_core_hash"],
                        table_fqn=row["table_fqn"],
                        raw_grain_candidates=raw,
                        declarations=declarations,
                    )
                    if proof:
                        row = dict(row, grain_candidates=proof.columns)
                effective.append(row)
            return cls.from_tables(
                effective,
                b_snapshot_ref=b_snapshot_ref,
                snapshot_status=snapshot_status,
                project_id=project_id,
            )

    def table_candidates(self, table_ref: str) -> list[PinnedTableProof]:
        tables, _ = self._lookup
        return list(tables.get(_table_parts(table_ref), ()))

    @cached_property
    def _lookup(self):
        names, denied = {}, set()
        for table in self.tables:
            parts = tuple(table.table_fqn.split("."))
            names.setdefault(parts, []).append(table)
            names.setdefault(parts[1:], []).append(table)
            names.setdefault(parts[-1:], []).append(table)
        for name in self.excluded_tables:
            parts = _table_parts(name)
            denied.update((parts, parts[-2:], parts[-1:]))
        return names, denied

    def resolve_table(self, table_ref: str) -> PinnedTableProof | AdmissionBlocker:
        return self._resolve_parts(table_ref, _table_parts(table_ref))

    def _resolve_parts(
        self, table_ref: str, parts: tuple[str, ...]
    ) -> PinnedTableProof | AdmissionBlocker:
        tables, denied = self._lookup
        if parts in denied:
            return AdmissionBlocker(
                code="TABLE_POLICY_DENIED",
                message="source excluded by snapshot policy",
                location="source_table",
            )
        candidates = tables.get(parts)
        if not candidates:
            return AdmissionBlocker(
                code="TABLE_NOT_FOUND",
                message=(
                    f"no queryable table matches {table_ref!r} in snapshot {self.b_snapshot_ref}"
                ),
                location="source_table",
            )
        if len(candidates) > 1:
            return AdmissionBlocker(
                code="TABLE_AMBIGUOUS",
                message=f"table reference {table_ref!r} matches multiple pinned tables",
                location="source_table",
            )
        return candidates[0]


class AdmissionBlocker(_StrictModel):
    code: str = Field(min_length=1)
    message: str = Field(min_length=1)
    location: str | None = None


class AdmittedSqlVariant(_StrictModel):
    metric_ref: str
    source_table_fqn: str
    raw_table_fqn: str
    formula: str
    logical_formula: str
    required_filters: list[str] = Field(default_factory=list)
    explanatory_notes: list[str] = Field(default_factory=list)
    logical_fields: dict[str, str] = Field(default_factory=dict)
    physical_column_casing: dict[str, str] = Field(default_factory=dict)
    proven_dimensions: list[str] = Field(default_factory=list)
    partition_fields: dict[str, str] = Field(default_factory=dict)
    grain_columns: list[str] = Field(default_factory=list)


class PhysicalOutcome(StrEnum):
    PROVEN = "proven"
    MISSING_METADATA = "missing_metadata"
    UNSAFE_OR_AMBIGUOUS = "unsafe_or_ambiguous"


_MISSING_PHYSICAL = {
    ("SOURCE_UNSPECIFIED", "source_table"),
    ("SOURCE_LOGICAL_ONLY", "source_table"),
    ("GRAIN_UNSPECIFIED", "grain"),
    ("GRAIN_UNPROVEN", "grain"),
    ("TABLE_NOT_FOUND", "source_table"),
    ("COLUMN_NOT_FOUND", "formula"),
    ("COLUMN_NOT_FOUND", "filter"),
    ("COLUMN_NOT_FOUND", "grain"),
    ("B_GRAIN_MISSING", "grain"),
}


MISSING_PHYSICAL_CODES = frozenset(code for code, _ in _MISSING_PHYSICAL)
COMPILER_LIMIT_CODES = frozenset({"MULTI_SOURCE_UNSUPPORTED", "FORMULA_UNSUPPORTED"})


def is_missing_metadata(blocker: AdmissionBlocker) -> bool:
    return (blocker.code, blocker.location) in _MISSING_PHYSICAL


class SqlVariantProofResult(_StrictModel):
    @property
    def outcome(self) -> PhysicalOutcome:
        if self.is_admitted and not self.blockers:
            return PhysicalOutcome.PROVEN
        if self.blockers and all(map(is_missing_metadata, self.blockers)):
            return PhysicalOutcome.MISSING_METADATA
        return PhysicalOutcome.UNSAFE_OR_AMBIGUOUS

    admitted: AdmittedSqlVariant | None = None
    rewritten_filters: list[str] = Field(default_factory=list)
    blockers: list[AdmissionBlocker] = Field(default_factory=list)

    @property
    def is_admitted(self) -> bool:
        return self.admitted is not None and not self.blockers


def variant_filter_suffix(
    required_filters: Sequence[str] | None = None,
    *,
    canonicalize: bool = True,
) -> str:
    filters = _canonical_filter_list(required_filters, canonicalize=canonicalize)
    if not filters:
        return ""
    digest = hashlib.sha256(json.dumps(filters, ensure_ascii=True).encode()).hexdigest()[:16]
    return "_v" + digest


def variant_scope_suffix(
    required_filters: Sequence[str] | None,
    variant_scope: str,
    *,
    canonicalize: bool = True,
) -> str:
    filters = _canonical_filter_list(required_filters, canonicalize=canonicalize)
    qualifier = json.dumps([filters, variant_scope], ensure_ascii=True)
    return "_s" + hashlib.sha256(qualifier.encode()).hexdigest()[:20]


def stable_variant_metric_ref(
    domain: str,
    metric_name: str,
    required_filters: Sequence[str] | None = None,
    *,
    variant_scope: str | None = None,
    opaque: bool = False,
    canonicalize: bool = True,
) -> str:
    """Return a deterministic Ossie metric ref that keeps filter variants separate."""
    if opaque:
        domain_slug = "d_" + hashlib.sha256(domain.encode("utf-8")).hexdigest()[:12]
    else:
        domain_slug = _slug_with_digest(domain, prefix="d", max_length=40, digest_length=12)
    suffix = (
        variant_scope_suffix(required_filters, variant_scope, canonicalize=canonicalize)
        if variant_scope
        else variant_filter_suffix(required_filters, canonicalize=canonicalize)
    )
    if opaque:
        metric_slug = "m_" + hashlib.sha256(metric_name.encode("utf-8")).hexdigest()[:12]
    else:
        metric_slug = _slug_with_digest(
            metric_name,
            prefix="m",
            max_length=48 - len(suffix),
            digest_length=12,
        )
    return f"metric:{domain_slug}__{metric_slug}{suffix}"


def is_sql_metric_expression(expression: str) -> bool:
    """Recognize SQL for routing, without granting execution eligibility."""
    if len(expression) > 16384 or "${" in expression or "(" not in expression:
        return False
    try:
        _reject_unsafe_sql_text(expression, max_depth=64)
        node = sqlglot.parse_one(expression, read="presto")
    except (ValueError, sqlglot.errors.SqlglotError, RecursionError):
        return False
    if not isinstance(node, (exp.Condition, exp.Subquery, exp.Filter, exp.WithinGroup, exp.Tuple)):
        return False
    found = False
    for index, part in enumerate(node.walk()):
        if index >= 1024 or part.depth > 64 or isinstance(part, (exp.DDL, exp.DML, exp.Command)):
            return False
        if isinstance(part, (exp.Identifier, exp.Anonymous)) and not part.name.isascii():
            return False
        if isinstance(part, (exp.Func, exp.Window)):
            found = True
    return found


def _prepare_formula(expression: str) -> tuple[str, exp.Expression]:
    _reject_unsafe_sql_text(expression)
    target, sql = split_top_level_assignment(expression)
    if target is not None and not _plain_label(target):
        raise ValueError("invalid formula assignment")
    node = _parse_single_sql(sql, formula=True)
    # SQLGlot tolerates empty/trailing commas, bare DISTINCT, and implicit aliases.
    tokens = expression_tokens(sql)
    pairs = set(pairwise(tokens))
    if (
        pairs & {(",", ")"), ("(", ","), (",", ","), ("DISTINCT", ")")}
        or tokens.count("WHEN") != tokens.count("THEN")
        or node.find(exp.Alias)
        or any(not d.expressions for d in node.find_all(exp.Distinct))
        or isinstance(node.unnest(), exp.Connector)
    ):
        raise ValueError("invalid formula syntax")
    if not isinstance(
        node if isinstance(node, exp.Subquery) else node.unnest(),
        (
            exp.Func,
            exp.Window,
            exp.WithinGroup,
            exp.Subquery,
            exp.Filter,
            exp.Column,
            exp.Literal,
            exp.Add,
            exp.Sub,
            exp.Mul,
            exp.Div,
            exp.Mod,
            exp.Neg,
        ),
    ):
        raise ValueError("expected a scalar metric expression")
    return sql, node


def _rewrite_columns(
    node: exp.Expression, aliases: Mapping[str, str], *, predicate: bool = False
) -> str:
    if not predicate and any(not _IDENTIFIER.fullmatch(value) for value in aliases.values()):
        raise ValueError("logical field names must be Ossie identifiers")

    def replace_column(current: exp.Expression) -> exp.Expression:
        if not isinstance(current, exp.Column):
            return current
        physical = _normalize_identifier(current.name)
        logical = aliases.get(physical, physical)
        if predicate and not _IDENTIFIER.fullmatch(logical):
            raise ValueError("logical field names must be Ossie identifiers")
        return exp.column(logical)

    return node.transform(replace_column).sql(dialect="presto")


def rewrite_filter(expression, aliases):
    """Use the same logical predicate for the proof and its source fact."""
    return _rewrite_columns(_parse_single_sql(expression), aliases, predicate=True)


def rewrite_physical_to_logical(
    expression: str,
    table_fqn: str | None = None,
    logical_field_map: Mapping[str, str] | None = None,
) -> str:
    """Validate a whitelisted aggregate and remove its single-source qualifiers."""
    if not isinstance(expression, str) or not expression.strip():
        raise ValueError("SQL expression is empty")
    sql, node = _prepare_formula(expression)
    if not aggregate_operands(sql):
        raise ValueError("formula is not a whitelisted aggregate")
    if node.find(exp.Distinct):
        raise ValueError("DISTINCT is not supported in dataset metrics")
    if table_fqn is not None and any(
        not _qualifier_matches(qualifier, table_fqn) for qualifier in _column_qualifiers(node)
    ):
        raise ValueError("formula table qualifier does not match the source table")
    return _rewrite_columns(node, _field_aliases(logical_field_map or {}))


_SQL_KEYWORDS = frozenset(
    "select from where join group order by having limit union as on in not and or case when "
    "drop alter create insert update delete truncate set values into with over partition distinct "
    "table then else end is null like between exists offset fetch grant revoke merge exec execute "
    "left right inner outer cross full all asc desc except intersect "
    "show describe explain use for share lock nowait wait call begin commit rollback pragma "
    "attach detach replace analyze vacuum copy load unload export import tables databases "
    "schemas columns indexes status "
    "abort analyse binlog checkpoint checksum close cluster comment deallocate declare discard do "
    "flush handler help install kill listen move notify optimize prepare purge reassign refresh "
    "reindex release rename repair reset resignal savepoint security shutdown signal start "
    "transaction uninstall unlisten unlock xa".split()
)


def _has_confusable_script(text: str) -> bool:
    has_latin = any("A" <= ch <= "Z" or "a" <= ch <= "z" for ch in text)
    has_confusable = any(0x0370 <= ord(ch) <= 0x052F or 0x1F00 <= ord(ch) <= 0x1FFF for ch in text)
    return has_confusable and (has_latin or "." in text)


def _is_sql_statement_fragment(name: str) -> bool:
    if not name.strip():
        return True
    for dialect_name in ("", "postgres", "doris", "presto"):
        dialect = sqlglot.Dialect.get_or_raise(dialect_name)
        try:
            tokens = dialect.tokenize(name)
            parser = dialect.parser(error_level=sqlglot.ErrorLevel.IMMEDIATE)
            parser._warn_unsupported = lambda: None
            parsed = parser.parse(tokens, name)
        except (sqlglot.errors.SqlglotError, RecursionError):
            return True
        if len(parsed) != 1 or parsed[0] is None:
            return True
        root = parsed[0].unnest()
        if not isinstance(root, (exp.Column, exp.Alias)):
            return True
        if " " in name:
            try:
                wrap_sql = f"SELECT 1 FROM {name}"
                wrap_tokens = dialect.tokenize(wrap_sql)
                wrap_parser = dialect.parser(error_level=sqlglot.ErrorLevel.IMMEDIATE)
                wrap_parser._warn_unsupported = lambda: None
                wrapped_list = wrap_parser.parse(wrap_tokens, wrap_sql)
            except (sqlglot.errors.SqlglotError, RecursionError):
                return True
            if len(wrapped_list) != 1 or not isinstance(wrapped_list[0], exp.Select):
                return True
            wrapped = wrapped_list[0]
            if any(
                wrapped.args.get(key)
                for key in (
                    "locks",
                    "joins",
                    "where",
                    "group",
                    "order",
                    "limit",
                    "having",
                    "qualify",
                    "windows",
                    "laterals",
                )
            ):
                return True
    return False


def _plain_label(name: str) -> bool:
    if _has_confusable_script(name) or _is_sql_statement_fragment(name):
        return False
    return all(
        word.isidentifier()
        and word.casefold() not in _SQL_KEYWORDS
        and all(c == "_" or c.isalnum() or unicodedata.category(c).startswith("M") for c in word)
        for word in name.split(" ")
    )


def _logical_source(name: str, catalog: PinnedZoneBCatalog) -> bool:
    if (
        unicodedata.normalize("NFKC", name) != name
        or any(map(_is_invisible_ignorable, name))
        or _has_confusable_script(name)
    ):
        return False
    if "." not in name:
        return _plain_label(name)
    parts = name.split(".")
    if (
        name.isascii()
        or len(parts) not in (2, 3)
        or not all(p.isidentifier() and _plain_label(p) for p in parts)
        or any(p.isascii() for p in parts)
    ):
        return False
    # Case folding can still map Unicode identifiers to ASCII catalog names.
    match = catalog.resolve_table(name.casefold())
    return isinstance(match, AdmissionBlocker) and match.code == "TABLE_NOT_FOUND"


def prove_sql_variant(
    evidence: SqlVariantEvidence | Mapping[str, Any],
    catalog: PinnedZoneBCatalog,
) -> SqlVariantProofResult:
    """Prove a single-source SQL variant against the exact pinned B catalog."""
    if not isinstance(evidence, SqlVariantEvidence):
        evidence = SqlVariantEvidence.model_validate(evidence)

    failures = []
    has_logical_source = False
    sources = []
    for name in evidence.source_tables:
        if name.isascii() and _table_parts(name) and not re.search(r"\s", name):
            sources.append(name)
        elif _logical_source(name, catalog):
            has_logical_source = True
        else:
            failures.append(
                AdmissionBlocker(
                    code="SOURCE_REJECTED",
                    message="invalid physical source",
                    location="source_table",
                )
            )
    resolved = [catalog.resolve_table(s) for s in sources]
    failures.extend(v for v in resolved if isinstance(v, AdmissionBlocker))
    tables = {v.table_fqn: v for v in resolved if isinstance(v, PinnedTableProof)}
    source = max(sources, key=lambda s: s.count("."), default=None)
    if source and any(not _qualifier_matches(s, source) for s in sources):
        source = None
        if all(b.code == "TABLE_NOT_FOUND" for b in failures):
            failures.append(
                AdmissionBlocker(
                    code="MULTI_SOURCE_UNSUPPORTED",
                    message="expected a single source",
                    location="source_tables",
                )
            )
    elif tables and any(isinstance(v, AdmissionBlocker) for v in resolved):
        failures.append(
            AdmissionBlocker(
                code="TABLE_AMBIGUOUS",
                message="source resolution is inconsistent",
                location="source_table",
            )
        )
    table = next(iter(tables.values())) if source and tables else None
    if not evidence.source_tables or has_logical_source:
        failures.append(
            AdmissionBlocker(
                code="SOURCE_LOGICAL_ONLY" if evidence.source_tables else "SOURCE_UNSPECIFIED",
                message="physical source not specified",
                location="source_table",
            )
        )
    try:
        aliases = _field_aliases(evidence.logical_field_map)
    except ValueError as exc:
        failures.append(
            AdmissionBlocker(
                code="LOGICAL_FIELD_COLLISION", message=str(exc), location="logical_field_map"
            )
        )
        aliases = {}
    if collision := _resolved_field_collision(aliases, action="map to"):
        failures.append(collision)
    references = [
        table.table_fqn if isinstance(table, PinnedTableProof) else name
        for name, table in zip(sources, resolved, strict=True)
    ]

    def check_qualifiers(node: exp.Expression, location: str) -> bool:
        valid = True
        qualifiers = _column_qualifiers(node)
        for source_node in node.find_all(exp.Table):
            qualifiers.add(".".join(part.name.casefold() for part in source_node.parts))
        for qualifier in sorted(qualifiers):
            matches = {ref for ref in references if _qualifier_matches(qualifier, ref)}
            resolution = None
            if _table_parts(qualifier):
                resolution = catalog.resolve_table(qualifier)
            elif not references and _IDENTIFIER.fullmatch(qualifier):
                # Bare names can identify policy conflicts but never authorize execution.
                resolution = catalog._resolve_parts(qualifier, (qualifier,))
            if isinstance(resolution, AdmissionBlocker) and resolution.code != "TABLE_NOT_FOUND":
                failures.append(resolution)
                valid = False
                continue
            if not references and isinstance(resolution, PinnedTableProof):
                tables[resolution.table_fqn] = resolution
            if references and not matches:
                failures.append(
                    AdmissionBlocker(
                        code="FILTER_REJECTED" if location == "filter" else "TABLE_MISMATCH",
                        message="column qualifier conflicts with the source table",
                        location=location,
                    )
                )
                valid = False
            elif len(matches) > 1:
                failures.append(
                    AdmissionBlocker(
                        code="TABLE_AMBIGUOUS",
                        message="ambiguous column qualifier",
                        location=location,
                    )
                )
                valid = False
        return valid

    required = []
    checked_columns = []
    logical_formula = None
    try:
        formula_sql, formula_node = _prepare_formula(evidence.formula)
        if check_qualifiers(formula_node, "formula"):
            formula_cols = [(column, "formula") for column in _columns_from_node(formula_node)]
            checked_columns.extend(formula_cols)
            if formula_node.find(exp.Distinct, exp.Subquery) or not executable_dataset_operands(
                formula_sql
            ):
                failures.append(
                    AdmissionBlocker(
                        code="FORMULA_UNSUPPORTED",
                        message="unsupported aggregate",
                        location="formula",
                    )
                )
            else:
                logical_formula = _rewrite_columns(formula_node, aliases)
                required.extend(formula_cols)
    except ValueError as exc:
        failures.append(
            AdmissionBlocker(code="FORMULA_REJECTED", message=str(exc), location="formula")
        )
    rewritten_filters = []
    for text in evidence.filter_predicates:
        try:
            node = _parse_single_sql(text)
            _validate_filter_ast(node)
            if not check_qualifiers(node, "filter"):
                continue
            rewritten_filters.append(_rewrite_columns(node, aliases, predicate=True))
            filter_cols = [(column, "filter") for column in _columns_from_node(node)]
            required.extend(filter_cols)
            checked_columns.extend(filter_cols)
        except ValueError as exc:
            failures.append(
                AdmissionBlocker(code="FILTER_REJECTED", message=str(exc), location="filter")
            )
    rewritten_filters = list(dict.fromkeys(rewritten_filters))
    declared = {_normalize_identifier(c.name) for c, _ in required}
    dimensions = []
    grain_nodes = []
    for location, names in (
        ("dimension", evidence.dimension_columns),
        ("grain", evidence.grain_columns),
    ):
        for name in names:
            try:
                column = _parse_column_reference(name)
            except ValueError as exc:
                failures.append(
                    AdmissionBlocker(
                        code=location.upper() + "_REJECTED", message=str(exc), location=location
                    )
                )
                continue
            if not check_qualifiers(column, location):
                continue
            declared.add(_normalize_identifier(column.name))
            checked_columns.append((column, location))
            if location == "dimension":
                dimensions.append(column)
            else:
                grain_nodes.append(column)
    fields = {key: aliases.get(key, key) for key in declared}
    if collision := _resolved_field_collision(fields):
        failures.append(collision)
    logical = set(fields.values())
    if any(not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]{0,47}", name) for name in logical):
        failures.append(
            AdmissionBlocker(
                code="FIELD_CONFLICT", message="invalid logical field", location="fields"
            )
        )
    try:
        if logical_formula is not None:
            _check_dataset_expression(logical_formula, logical, "expression.sql")
    except Invalid as exc:
        failures.append(
            AdmissionBlocker(code="FORMULA_REJECTED", message=str(exc), location="formula")
        )
    for text in rewritten_filters:
        try:
            scoped_predicate(text, logical, "required_filters", window=True)
        except Invalid as exc:
            failures.append(
                AdmissionBlocker(code="FILTER_REJECTED", message=str(exc), location="filter")
            )
    if table is None:
        unqualified_grains = [node for node in grain_nodes if not node.table]
        owners_by_grain = {
            id(node): [
                pinned.table_fqn
                for pinned in tables.values()
                if _normalize_identifier(node.name) in pinned.columns
            ]
            for node in unqualified_grains
        }
        for pinned in tables.values():
            attributable = [
                node
                for node in grain_nodes
                if (
                    node.table
                    and any(
                        _qualifier_matches(q, pinned.table_fqn) for q in _column_qualifiers(node)
                    )
                )
                or (not node.table and owners_by_grain.get(id(node)) == [pinned.table_fqn])
            ]
            failures.extend(_table_blockers(pinned, attributable, require_grain=False))
            for column, loc in checked_columns:
                if not column.table or any(
                    _qualifier_matches(q, pinned.table_fqn) for q in _column_qualifiers(column)
                ):
                    if (col_blocker := _prove_column(pinned, column, loc)) and (
                        col_blocker.code != "COLUMN_NOT_FOUND"
                    ):
                        failures.append(col_blocker)
        shared_grains = [
            node for node in unqualified_grains if len(owners_by_grain.get(id(node), ())) > 1
        ]
        if shared_grains:
            shared_names = {_normalize_identifier(node.name) for node in shared_grains}
            candidate_tables = [
                pinned
                for pinned in tables.values()
                if shared_names.issubset(pinned.columns) and pinned.grain_candidates
            ]
            if candidate_tables and not any(
                not _table_blockers(pinned, shared_grains, require_grain=False)
                for pinned in candidate_tables
            ):
                failures.append(
                    AdmissionBlocker(
                        code="GRAIN_MISMATCH",
                        message="declared grain does not match any resolved table grain",
                        location="grain",
                    )
                )
        return SqlVariantProofResult(
            blockers=_unique_blockers(failures), rewritten_filters=rewritten_filters
        )
    blockers = failures
    rewritten_fields = {}
    for column, location in required:
        if blocker := _prove_column(table, column, location):
            blockers.append(blocker)
        key = _normalize_identifier(column.name)
        rewritten_fields[key] = fields[key]
    for column, location in checked_columns:
        if (col_blocker := _prove_column(table, column, location)) and (
            col_blocker.code != "COLUMN_NOT_FOUND"
        ):
            blockers.append(col_blocker)
    proven_dimensions = []
    for dimension_node in dimensions:
        blocker = _prove_column(table, dimension_node, "dimension")
        if blocker:
            if blocker.code == "COLUMN_NOT_FOUND":
                continue
            blockers.append(blocker)
            continue
        physical = _normalize_identifier(dimension_node.name)
        rewritten_fields[physical] = fields[physical]
        proven_dimensions.append(rewritten_fields[physical])

    blockers.extend(_table_blockers(table, grain_nodes, require_grain=True))
    grain_physical = [_normalize_identifier(node.name) for node in grain_nodes]
    rewritten_fields.update((key, fields[key]) for key in grain_physical)
    partition_fields = {key: aliases.get(key, key) for key in table.partition_columns}
    all_fields = rewritten_fields | partition_fields
    if partition_fields and (collision := _resolved_field_collision(all_fields)):
        blockers.append(collision)

    grain = list(dict.fromkeys(fields[column] for column in grain_physical))
    blockers = _unique_blockers(blockers)
    if blockers or logical_formula is None:
        return SqlVariantProofResult(blockers=blockers, rewritten_filters=rewritten_filters)
    metric_ref = stable_variant_metric_ref(
        evidence.domain,
        evidence.metric_name,
        rewritten_filters,
    )
    return SqlVariantProofResult(
        admitted=AdmittedSqlVariant(
            metric_ref=metric_ref,
            source_table_fqn=table.table_fqn,
            raw_table_fqn=table.raw_table_fqn,
            formula=formula_sql,
            logical_formula=logical_formula,
            required_filters=rewritten_filters,
            explanatory_notes=list(evidence.explanatory_notes),
            logical_fields=rewritten_fields,
            physical_column_casing={key: table.exact_column_name(key) for key in all_fields},
            proven_dimensions=list(dict.fromkeys(proven_dimensions)),
            partition_fields=partition_fields,
            grain_columns=grain,
        )
    )


def _table_blockers(
    table: PinnedTableProof, grain_nodes: list[exp.Column], *, require_grain: bool
) -> list[AdmissionBlocker]:
    blockers = []
    # Only an empty candidate list means missing metadata. Dropping a malformed
    # member could turn a composite key into a valid-looking shorter one.
    candidates = [set(candidate) for candidate in table.grain_candidates]
    if not candidates:
        blockers.append(
            AdmissionBlocker(
                code="B_GRAIN_MISSING", message="missing pinned grain", location="grain"
            )
        )
    elif any(
        not candidate
        or len(candidate) != len(set(candidate))
        or any(
            not _IDENTIFIER.fullmatch(key) or table._lookup.get(key) is None for key in candidate
        )
        for candidate in table.grain_candidates
    ):
        blockers.append(
            AdmissionBlocker(
                code="GRAIN_MISMATCH", message="invalid pinned grain", location="grain"
            )
        )
    grain_physical = [_normalize_identifier(node.name) for node in grain_nodes]
    if not grain_physical:
        if candidates and require_grain:
            # Keep the legacy diagnostic first for consumers that display it directly.
            for code in ("GRAIN_UNPROVEN", "GRAIN_UNSPECIFIED"):
                blockers.append(
                    AdmissionBlocker(
                        code=code,
                        message="explicit physical grain columns are required",
                        location="grain",
                    )
                )
    else:
        proven_grain = set()
        for grain_node in grain_nodes:
            blocker = _prove_column(table, grain_node, "grain")
            if blocker:
                blockers.append(blocker)
            else:
                proven_grain.add(_normalize_identifier(grain_node.name))
        grain_set = set(grain_physical)
        has_missing_grain_col = any(
            b.location == "grain" and b.code == "COLUMN_NOT_FOUND" for b in blockers
        )
        if candidates and (
            (not has_missing_grain_col and grain_set not in candidates)
            or (
                has_missing_grain_col
                and proven_grain
                and not any(proven_grain <= candidate for candidate in candidates)
            )
        ):
            blockers.append(
                AdmissionBlocker(
                    code="GRAIN_MISMATCH",
                    message=(
                        "explicit physical grain does not exactly match a pinned grain candidate"
                    ),
                    location="grain",
                )
            )

    for physical in table.partition_columns:
        if blocker := _prove_column(table, exp.column(physical), "partition"):
            blockers.append(blocker)
    return blockers


def _row_value(row: Any, *names: str) -> Any:
    for name in names:
        if isinstance(row, Mapping) and name in row:
            return row[name]
        value = getattr(row, name, None)
        if value is not None:
            return value
    return None


def _table_from_row(
    row: PinnedTableProof | Mapping[str, Any] | ZoneBTableSnapshot,
    snapshot_ref: str,
    *,
    project_id: str | None = None,
) -> PinnedTableProof:
    from .field_label_evidence import claims_partition_label, pinned_column_label

    batch_id = _row_value(row, "batch_id")
    identities = (_row_value(row, "snapshot_ref"), batch_id)
    proven = (
        bool(project_id)
        and _row_value(row, "project_id") == project_id
        and snapshot_ref in identities
        and all(value is None or value == snapshot_ref for value in identities)
    )
    if isinstance(row, PinnedTableProof):
        updates: dict[str, Any] = {}
        if row.snapshot_ref is None:
            updates["snapshot_ref"] = snapshot_ref
        if project_id is not None and row.project_id is None:
            updates["project_id"] = project_id
        proof = row.model_copy(update=updates)
        identity = (project_id, snapshot_ref, proof.table_fqn)
        proof._labels = tuple(item for item in row._labels if proven and item[:3] == identity)
        proof._column_types = tuple(
            item for item in row._column_types if proven and item[:3] == identity
        )
        if not proven or not row.unique_partition_column():
            proof._partition_proof = None
        if not proven:
            proof._partition_claims = frozenset()
        return proof
    if isinstance(row, ZoneBTableSnapshot) or _row_value(row, "columns_json") is not None:
        try:
            metadata = read_schema(row).columns
            columns = list(metadata)
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            raise ValueError("invalid pinned columns or B1 schema") from exc
    else:
        raw_columns = _row_collection(row, "columns")
        if not isinstance(raw_columns, (list, tuple)) or not raw_columns:
            raise ValueError("invalid pinned columns")
        columns = [
            item.get("column_name", item.get("name")) if isinstance(item, Mapping) else item
            for item in raw_columns
        ]
        metadata = {
            name: item
            for name, item in zip(columns, raw_columns, strict=True)
            if isinstance(name, str) and isinstance(item, Mapping)
        }
    if any(not isinstance(c, str) or not _IDENTIFIER.fullmatch(c) for c in columns):
        raise ValueError("invalid pinned columns")
    partitions = _row_collection(row, "partition_columns")
    if not isinstance(partitions, (tuple, list)):
        raise ValueError("invalid pinned partition column list")
    proof = PinnedTableProof(
        table_fqn=str(_row_value(row, "table_fqn") or ""),
        columns=columns,
        raw_columns=_row_value(row, "raw_columns") or (),
        partition_columns=partitions,
        grain_candidates=_normalize_grain_candidates(_row_collection(row, "grain_candidates")),
        query_policy=str(_row_value(row, "query_policy") or "queryable"),
        snapshot_ref=snapshot_ref,
        project_id=project_id or _row_value(row, "project_id"),
    )
    if not proven:
        return proof
    proof._partition_claims = frozenset(
        name.casefold() for name, item in metadata.items() if claims_partition_label(item)
    )
    # A snapshot_ref alone identifies a catalog view, not the original batch.
    if project_id and batch_id == snapshot_ref and len(proof.partition_columns) == 1:
        name = proof.partition_columns[0]
        if proof.columns.count(name) == 1:
            proof._partition_proof = (project_id, snapshot_ref, proof.table_fqn, name)
    restricted = {*proof.columns, *proof.table_fqn.split(".")}
    # Missing type evidence is distinct from an explicitly malformed type.
    types = []
    for name, item in metadata.items():
        if "data_type" in item:
            physical = item["data_type"]
            value = physical.strip().casefold() if isinstance(physical, str) else ""
            types.append((proof.project_id, snapshot_ref, proof.table_fqn, name.casefold(), value))
    proof._column_types = tuple(types)
    proof._labels = tuple(
        (proof.project_id, snapshot_ref, proof.table_fqn, name.casefold(), label)
        for name, item in metadata.items()
        if (label := pinned_column_label(item, name, restricted))
    )
    return proof


def _row_collection(row: Any, name: str) -> Any:
    if (value := _row_value(row, name)) is not None:
        return value
    raw = _row_value(row, name + "_json")
    if raw is None:
        return []
    return json.loads(raw) if isinstance(raw, str) else raw


def _normalize_grain_candidates(value: Any) -> list[list[str]]:
    if not isinstance(value, list):
        raise ValueError("invalid pinned grain candidates")
    if not value:
        return []
    if all(isinstance(item, str) for item in value):
        return [list(value)]
    result = []
    for candidate in value:
        if isinstance(candidate, Mapping):
            candidate = candidate.get("columns", candidate.get("grain", []))
        if (
            not isinstance(candidate, list)
            or not candidate
            or not all(isinstance(item, str) for item in candidate)
        ):
            raise ValueError("invalid pinned grain candidate")
        result.append(list(candidate))
    return result


def _normalize_identifier(value: str, table_fqn: str | None = None) -> str:
    value = str(value).strip()
    if "." in value:
        qualifier, name = value.rsplit(".", 1)
        # Preserve a conflicting qualifier so schema and grain checks reject it.
        if table_fqn is None or _qualifier_matches(qualifier, table_fqn):
            value = name
    return value.casefold()


def _normalize_fqn(value: str) -> str:
    parts = _table_parts(value)
    if len(parts) != 3:
        raise ValueError("pinned table_fqn must have three parts")
    return ".".join(parts)


def _table_parts(value: str) -> tuple[str, ...]:
    parts = tuple(part.strip().casefold() for part in str(value).split("."))
    if len(parts) not in (2, 3) or not all(_IDENTIFIER.fullmatch(part) for part in parts):
        return ()
    return parts


def _slug(value: str, *, fallback: str) -> str:
    normalized = (
        unicodedata.normalize("NFKD", str(value)).encode("ascii", "ignore").decode().lower()
    )
    slug = _SLUG_PART.sub("_", normalized).strip("_")
    if not slug:
        slug = fallback
    if not slug[0].isalpha():
        slug = "v_" + slug
    return slug


def _slug_with_digest(
    value: str,
    *,
    prefix: str,
    max_length: int,
    digest_length: int,
) -> str:
    raw = str(value)
    base = _slug(raw, fallback=prefix)
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:digest_length]
    stem_limit = max(1, max_length - 1 - digest_length)
    stem = base[:stem_limit].rstrip("_") or prefix
    return f"{stem}_{digest}"


def _legacy_canonical_filter(value: str) -> str:
    text = str(value).strip()
    try:
        return sqlglot.parse_one(text, read="presto").sql(dialect="presto")
    except (sqlglot.errors.SqlglotError, RecursionError):
        return text


def _strip_redundant_parens(node: exp.Expression) -> exp.Expression:
    if not isinstance(node, exp.Paren):
        return node
    inner = node.this
    if isinstance(inner, exp.Paren):
        return inner
    parent = node.parent
    if parent is None:
        return inner
    if isinstance(parent, (exp.And, exp.Or)) and not (
        isinstance(inner, exp.Or) and isinstance(parent, exp.And)
    ):
        return inner
    if isinstance(inner, (exp.Column, exp.Literal, exp.Identifier, exp.Null, exp.Boolean)):
        return inner
    return node


def _flatten_and(node: exp.Expression) -> list[exp.Expression]:
    node = _unwrap_parens(node)
    if isinstance(node, exp.And):
        return _flatten_and(node.this) + _flatten_and(node.expression)
    return [node]


def _flatten_or(node: exp.Expression) -> list[exp.Expression]:
    node = _unwrap_parens(node)
    if isinstance(node, exp.Or):
        return _flatten_or(node.this) + _flatten_or(node.expression)
    return [node]


def _unwrap_parens(node: exp.Expression) -> exp.Expression:
    rendered = node.sql(dialect="presto")
    while True:
        nxt = node.transform(_strip_redundant_parens, copy=True)
        nxt_rendered = nxt.sql(dialect="presto")
        if nxt_rendered == rendered:
            return node
        node, rendered = nxt, nxt_rendered


def _canonicalize_predicate_node(node: exp.Expression) -> str:
    node = _unwrap_parens(node)
    if isinstance(node, exp.Or):
        disjuncts = sorted({_canonicalize_predicate_node(part) for part in _flatten_or(node)})
        return " OR ".join(disjuncts)
    if isinstance(node, exp.And):
        conjuncts = sorted({_canonicalize_predicate_node(part) for part in _flatten_and(node)})
        rendered = [
            f"({c})" if " OR " in c and not (c.startswith("(") and c.endswith(")")) else c
            for c in conjuncts
        ]
        return " AND ".join(rendered)
    return node.sql(dialect="presto")


def _canonical_filter(value: str) -> str:
    text = str(value).strip()
    try:
        node = sqlglot.parse_one(text, read="presto")
        return _canonicalize_predicate_node(node)
    except (sqlglot.errors.SqlglotError, RecursionError):
        return text


def _canonical_filter_list(
    required_filters: Sequence[str] | None,
    *,
    canonicalize: bool = True,
) -> tuple[str, ...]:
    if not required_filters:
        return ()
    if not canonicalize:
        return tuple(sorted(_legacy_canonical_filter(value) for value in required_filters))
    parts: list[str] = []
    for value in required_filters:
        text = str(value).strip()
        try:
            node = sqlglot.parse_one(text, read="presto")
            for conjunct in _flatten_and(node):
                parts.append(_canonicalize_predicate_node(conjunct))
        except (sqlglot.errors.SqlglotError, RecursionError):
            parts.append(text)
    return tuple(sorted(set(parts)))


def _parse_single_sql(text: str, *, formula: bool = False) -> exp.Expression:
    if not isinstance(text, str) or not text.strip():
        raise ValueError("SQL expression is empty")
    _reject_unsafe_sql_text(text)
    try:
        parsed = [
            sqlglot.parse_one(text, read=dialect)
            for dialect in ("doris", "presto", "postgres", "mysql")
        ]
    except (sqlglot.errors.SqlglotError, RecursionError) as exc:
        raise ValueError("SQL expression cannot be parsed") from exc
    node = parsed[0]

    # VARIANCE denotes population or sample variance depending on the dialect.
    # It is never executable. Compare only its operands for pending evidence.
    def shape(tree):
        if formula and tree.find(exp.VariancePop, exp.Variance):
            tree = tree.transform(
                lambda n: (
                    exp.Variance(**n.args) if isinstance(n, (exp.VariancePop, exp.Variance)) else n
                )
            )
        return _dialect_shape(tree)

    canonical = shape(node)
    if any(shape(other) != canonical for other in parsed[1:]):
        raise ValueError("SQL expression has ambiguous dialect semantics")
    if any(current.comments for current in node.walk()):
        raise ValueError("SQL comments are not admitted")
    if node.find(exp.DDL, exp.DML, exp.Command, exp.Anonymous) or (
        not formula and node.find(exp.Window)
    ):
        raise ValueError("SQL expression contains an unsafe construct")
    if node.find(exp.Subquery, exp.Select, exp.Union) and not (
        formula
        and not isinstance(node, exp.Select)
        and not node.find(exp.Union, exp.Into, exp.Lock)
        and all(
            len(query.expressions) == 1 and query.expressions[0].find(exp.AggFunc)
            for query in node.find_all(exp.Select)
        )
    ):
        raise ValueError("subqueries and query statements are not admitted")
    return parsed[1]


def _dialect_shape(node: exp.Expression):
    if node.find(exp.Div, exp.Is, exp.Ordered):
        node = node.transform(_normalize_dialect_ast)
    return node.dump()


def _normalize_dialect_ast(current: exp.Expression) -> exp.Expression:
    if isinstance(current, exp.Ordered):
        # Window order defaults vary across dialects. Windows are never compiled.
        current.args.pop("nulls_first", None)
    if isinstance(current, exp.Div):
        current.set("typed", True)
        current.set("safe", False)
    if isinstance(current, exp.Is) and current.args.get("negate"):
        current.args.pop("negate", None)
        return exp.Not(this=current)
    return current


def _is_invisible_ignorable(char: str) -> bool:
    codepoint = ord(char)
    return (
        codepoint in {0x034F, 0x115F, 0x1160, 0x17B4, 0x17B5, 0x3164, 0xFEFF, 0xFFA0}
        or 0x180B <= codepoint <= 0x180F
        or 0x200B <= codepoint <= 0x200F
        or 0x202A <= codepoint <= 0x202E
        or 0x2060 <= codepoint <= 0x206F
        or 0xFE00 <= codepoint <= 0xFE0F
        or 0xE0000 <= codepoint <= 0xE01EF
    )


def _reject_unsafe_sql_text(text: str, *, max_depth: int | None = None) -> None:
    if unicodedata.normalize("NFKC", text) != text:
        raise ValueError("SQL compatibility characters are not admitted")
    for char in text:
        category = unicodedata.category(char)
        if (
            (category in {"Cf", "Cc", "Cs", "Co", "Cn", "Zl", "Zp"} and char not in "\t\r\n")
            or (char.isspace() and char not in " \t\r\n")
            or _is_invisible_ignorable(char)
        ):
            raise ValueError("SQL invisible and control characters are not admitted")
    if any(token in text for token in ("--", "/*", "*/")) or ";" in text:
        raise ValueError("SQL comments and delimiters are not admitted")
    quote_open = False
    depth = 0
    index = 0
    while index < len(text):
        char = text[index]
        if quote_open:
            if char == "\\":
                raise ValueError("backslash escapes inside strings are not admitted")
            if char == "'":
                if index + 1 < len(text) and text[index + 1] == "'":
                    index += 2
                    continue
                quote_open = False
            index += 1
            continue
        if char == "'":
            quote_open = True
            index += 1
            continue
        if max_depth is not None:
            depth += (char == "(") - (char == ")")
            if depth > max_depth:
                raise ValueError("SQL expression is too deeply nested")
        if char == "#":
            raise ValueError("SQL comments are not admitted")
        if char in {";", '"', "`", "\\"}:
            raise ValueError("SQL delimiters and quoted identifiers are not admitted")
        index += 1
    if quote_open:
        raise ValueError("SQL string literal is not closed")


def _validate_filter_ast(node: exp.Expression) -> None:
    node = node.unnest()
    if isinstance(node, (exp.And, exp.Or)):
        _validate_filter_ast(node.this)
        _validate_filter_ast(node.expression)
        return
    if isinstance(node, exp.Not):
        _validate_filter_ast(node.this)
        return
    if isinstance(node, (exp.EQ, exp.NEQ, exp.LT, exp.LTE, exp.GT, exp.GTE)):
        left, right = node.this.unnest(), node.expression.unnest()
        if not (
            (isinstance(left, exp.Column) and _is_filter_literal(right))
            or (isinstance(right, exp.Column) and _is_filter_literal(left))
        ):
            raise ValueError("filters must compare a table column with a literal")
        return
    if isinstance(node, exp.In):
        target = node.this.unnest()
        if not isinstance(target, exp.Column) or not node.expressions or node.args.get("query"):
            raise ValueError("IN filters must use a table column and literals")
        if not all(_is_filter_literal(value.unnest()) for value in node.expressions):
            raise ValueError("IN filters must use a table column and literals")
        return
    if isinstance(node, exp.Is):
        target = node.this.unnest()
        if not isinstance(target, exp.Column) or not isinstance(node.expression, exp.Null):
            raise ValueError("IS filters must compare a table column with NULL")
        return
    raise ValueError("filter expression is not admitted")


def _is_filter_literal(node: exp.Expression) -> bool:
    node = node.unnest()
    return isinstance(node, (exp.Literal, exp.Boolean)) or (
        isinstance(node, exp.Neg) and isinstance(node.this.unnest(), exp.Literal)
    )


def _columns_from_node(node: exp.Expression) -> list[exp.Column]:
    return list(node.find_all(exp.Column))


def _column_qualifiers(node: exp.Expression) -> set[str]:
    result = set()
    for column in _columns_from_node(node):
        if len(column.parts) > 1:
            result.add(".".join(part.name.casefold() for part in column.parts[:-1]))
    return result


def _qualifier_matches(qualifier: str, table_fqn: str) -> bool:
    table_parts = _table_parts(table_fqn)
    qualifier_parts = tuple(qualifier.casefold().split("."))
    return bool(qualifier_parts) and (
        qualifier_parts == table_parts
        or qualifier_parts == table_parts[1:]
        or qualifier_parts == table_parts[-1:]
    )


def _field_aliases(field_map: Mapping[str, str]) -> dict[str, str]:
    aliases = {}
    for physical, logical in field_map.items():
        if aliases.setdefault(_normalize_identifier(physical), logical) != logical:
            raise ValueError("one physical column maps to multiple logical fields")
    return aliases


def _resolved_field_collision(
    rewritten_fields: Mapping[str, str], *, action="resolve to"
) -> AdmissionBlocker | None:
    logical_sources: dict[str, str] = {}
    for physical, logical in rewritten_fields.items():
        normalized_logical = logical.casefold()
        previous = logical_sources.get(normalized_logical)
        if previous is not None and previous != physical:
            first, second = sorted((previous, physical))
            return AdmissionBlocker(
                code="LOGICAL_FIELD_COLLISION",
                message=(
                    f"physical columns {first!r} and {second!r} {action} the same logical field"
                ),
                location="logical_field_map",
            )
        logical_sources[normalized_logical] = physical
    return None


def _prove_column(
    table: PinnedTableProof,
    column: exp.Column,
    location: str,
) -> AdmissionBlocker | None:
    if column.table and not _qualifier_matches(
        ".".join(part.name.casefold() for part in column.parts[:-1]), table.table_fqn
    ):
        return AdmissionBlocker(
            code="TABLE_MISMATCH",
            message="column qualifier conflicts with the pinned source table",
            location=location,
        )
    name = _normalize_identifier(column.name)
    names = table._lookup
    if name not in names:
        return AdmissionBlocker(
            code="COLUMN_NOT_FOUND",
            message=f"column {column.name!r} is absent from the pinned table",
            location=location,
        )
    if names[name] is None:
        return AdmissionBlocker(
            code="COLUMN_AMBIGUOUS",
            message=f"column {column.name!r} has case-insensitive duplicate definitions",
            location=location,
        )
    return None


def _parse_column_reference(value: str) -> exp.Column:
    node = _parse_single_sql(value)
    if not isinstance(node, exp.Column) or not node.name:
        raise ValueError(f"{value!r} is not a physical column reference")
    return node


def _unique_blockers(blockers: list[AdmissionBlocker]) -> list[AdmissionBlocker]:
    seen = set()
    result = []
    for blocker in blockers:
        key = (blocker.code, blocker.location, blocker.message)
        if key not in seen:
            seen.add(key)
            result.append(blocker)
    # NativePlan displays the first diagnostic. Preserve discovery order within each tier.
    return sorted(result, key=lambda b: (is_missing_metadata(b), b.code in COMPILER_LIMIT_CODES))
