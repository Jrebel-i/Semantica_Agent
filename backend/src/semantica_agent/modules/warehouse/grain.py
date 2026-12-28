"""Project-scoped, immutable grain evidence over a delivered Zone B snapshot."""

import json
import re
from collections import defaultdict
from dataclasses import dataclass
from hashlib import sha256
from uuid import uuid4

import sqlglot
from sqlalchemy import func, select, text
from sqlglot import exp
from sqlglot.errors import SqlglotError

from semantica_agent.core.errors import AppError
from semantica_agent.core.request_context import current_request_id
from semantica_agent.modules.distillation.evolution_models import (
    ZoneBGrainDeclaration as Declaration,
)
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.usecases import _record_audit, _utc_now
from semantica_agent.modules.projects.pg_scope import authorize_grain_scope

from .models import DtbPullBatch, DtbPullConfig, ZoneBTableSnapshot, ZoneBTaskSnapshot
from .publication import lock_project


@dataclass(frozen=True)
class GrainProof:
    source: str
    columns: list[str]
    declaration_id: str | None = None
    version: int | None = None
    grain_digest: str | None = None


def _valid(columns, available):
    return (
        isinstance(columns, list)
        and bool(columns)
        and all(isinstance(c, str) and c and c in available for c in columns)
        and len(set(columns)) == len(columns)
    )


_SQL_GRAIN_HINT_RE = re.compile(r"\b(?:group|row_number|merge)\b", re.I)


def _names(table):
    return {c["column_name"] for c in json.loads(table.columns_json)}


def infer_grain_candidates(table_snapshot, b3_tasks=(), *, columns=None) -> list[list[str]]:
    """Suggestions only. Reject partial matches, expressions and unknown output names."""
    cols = json.loads(table_snapshot.columns_json) if columns is None else columns
    names = {c["column_name"] for c in cols}
    result = []

    def suggest(columns):
        if _valid(columns, names) and columns not in result:
            result.append(columns)

    for c in cols:
        name = c["column_name"]
        if re.search(r"(?:^|_)(id|key|no|code)$", name, re.I) or re.search(
            r"主键|唯一|primary key|unique", c.get("column_comment") or c.get("comment") or "", re.I
        ):
            suggest([name])
    texts = [getattr(table_snapshot, "b3_etl_sql", "")]
    for task in b3_tasks:
        if isinstance(task, str):
            texts.append(task)
        elif isinstance(task, dict):
            texts.append(task.get("b3_redacted_sql") or task.get("sql"))
        else:
            texts.append(task.b3_redacted_sql)
    for sql in dict.fromkeys(filter(None, texts)):
        if not _SQL_GRAIN_HINT_RE.search(sql):
            continue
        try:
            trees = sqlglot.parse(sql, read="spark")
        except (SqlglotError, RecursionError):
            continue
        for tree in filter(None, trees):
            for node in tree.find_all(exp.Group, exp.Window, exp.Merge):
                if isinstance(node, exp.Group):
                    keys = node.expressions
                elif isinstance(node, exp.Window) and isinstance(node.this, exp.RowNumber):
                    keys = node.args.get("partition_by") or []
                elif isinstance(node, exp.Merge) and node.args.get("on"):
                    alias = node.this.alias_or_name
                    keys = [c for c in node.args["on"].find_all(exp.Column) if c.table == alias]
                else:
                    continue
                if all(isinstance(k, exp.Column) for k in keys):
                    suggest([k.name for k in keys])
    return result


def _digest(row, columns):
    identity = [
        row.project_id,
        row.batch_id,
        row.table_fqn,
        row.scope_hash,
        row.schema_core_hash,
        row.declaration_id,
        row.version,
        columns,
    ]
    return sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()


def _authorize(db, pid, actor, write):
    from .usecases import _require_warehouse_project

    require_permission(actor, "knowledge:assets", project_id=pid)
    if write:
        lock_project(db, pid)
    _require_warehouse_project(db, pid, archived_message="归档项目不可管理粒度")
    authorize_grain_scope(db, project_id=pid, actor_user_id=actor.user.user_id, write=write)


def _batch(db, pid):
    batch = _latest_import(db, pid)
    config = db.get(DtbPullConfig, pid)
    if not batch or (config and (config.baseline_pending or config.scope_hash != batch.scope_hash)):
        raise AppError.conflict("GRAIN_BATCH_UNAVAILABLE", "当前授权范围暂无已交付的数仓批次")
    return batch


def _audit(db, row, actor, reason=None):
    _record_audit(
        db,
        action="grain_" + row.state.lower(),
        outcome="success",
        now=_utc_now(),
        actor_user_id=actor.user.user_id,
        actor_username=actor.user.username,
        session_id=actor.session_id,
        request_id=current_request_id.get() or uuid4().hex,
        project_id=row.project_id,
        target_id=row.declaration_id,
        reason_code=reason,
    )


def _terminate(db, row, actor, reason=None):
    from ..builds.impacts import grain_invalidated

    if reason is None:
        row.state = "SUPERSEDED"
    else:
        row.state = "REVOKED"
        row.revoked_by_user_id = actor.user.user_id
        row.revoked_at = _utc_now()
    _audit(db, row, actor, reason)
    db.flush()
    grain_invalidated(db, row)


def _result(row):
    return dict(
        table_fqn=row.table_fqn,
        state=row.state,
        declaration_id=row.declaration_id,
        version=row.version,
        grain_digest=row.grain_digest,
    )


def _verified_columns(row, table, *, available_names=None):
    try:
        columns = json.loads(row.grain_columns_json)
        names = _names(table) if available_names is None else available_names
        if _valid(columns, names) and _digest(row, columns) == row.grain_digest:
            return columns
    except (TypeError, ValueError, KeyError, RecursionError):
        return None
    return None


def _matches(item, batch, table):
    return (
        table is not None
        and item.get("batch_id") == batch.batch_id
        and item.get("scope_hash") == batch.scope_hash
        and item.get("schema_core_hash") == table.schema_core_hash
    )


def confirm_grain_declarations(db, *, project_id, actor, items, expected_batch_id=None):
    _authorize(db, project_id, actor, True)
    batch = _batch(db, project_id)
    names = [i["table_fqn"] for i in items]
    tables = {
        t.table_fqn: t
        for t in db.scalars(
            select(ZoneBTableSnapshot)
            .filter_by(project_id=project_id, batch_id=batch.batch_id)
            .where(ZoneBTableSnapshot.table_fqn.in_(names))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    }
    previous = {
        r.table_fqn: r
        for r in db.scalars(
            select(Declaration)
            .filter_by(project_id=project_id, batch_id=batch.batch_id, scope_hash=batch.scope_hash)
            .where(Declaration.table_fqn.in_(names))
            .order_by(Declaration.version)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    }
    results = []
    seen = set()
    for item in items:
        name = item["table_fqn"]
        if name in seen:
            results.append(dict(table_fqn=name, error_code="GRAIN_DUPLICATE_TABLE"))
            continue
        seen.add(name)
        table = tables.get(name)
        columns = item.get("columns", item.get("grain_columns"))
        if expected_batch_id not in (None, batch.batch_id) or not _matches(item, batch, table):
            results.append(dict(table_fqn=name, error_code="GRAIN_SNAPSHOT_CHANGED"))
            continue
        if len(name) > 255 or not _valid(columns, _names(table)):
            results.append(dict(table_fqn=name, error_code="GRAIN_COLUMNS_INVALID"))
            continue
        raw = json.loads(table.grain_candidates_json)
        if raw != [] and raw != columns:
            results.append(dict(table_fqn=name, error_code="GRAIN_B1_CONFLICT"))
            continue
        prior = previous.get(name)
        if prior and prior.state == "CONFIRMED":
            verified = _verified_columns(prior, table)
            if prior.schema_core_hash == table.schema_core_hash and verified is None:
                results.append(dict(table_fqn=name, error_code="GRAIN_DECLARATION_INVALID"))
                continue
            if prior.schema_core_hash == table.schema_core_hash and verified == columns:
                results.append(_result(prior))
                continue
            _terminate(db, prior, actor)
        row = Declaration(
            project_id=project_id,
            batch_id=batch.batch_id,
            table_fqn=name,
            scope_hash=batch.scope_hash,
            schema_core_hash=table.schema_core_hash,
            declaration_id=uuid4().hex,
            version=prior.version + 1 if prior else 1,
            supersedes_id=prior.declaration_id if prior else None,
            state="CONFIRMED",
            grain_columns_json=json.dumps(columns),
            business_meaning=item.get("business_meaning"),
            evidence_refs_json=json.dumps(item.get("evidence_refs", [])),
            confirmed_by_user_id=actor.user.user_id,
            confirmed_at=_utc_now(),
        )
        row.grain_digest = _digest(row, columns)
        db.add(row)
        _audit(db, row, actor)
        db.flush()
        previous[name] = row
        results.append(_result(row))
    return results


def revoke_grain_declaration(
    db, *, project_id, actor, declaration_id, reason, expected=None, expected_batch_id=None
):
    _authorize(db, project_id, actor, True)
    row = db.scalar(
        select(Declaration)
        .filter_by(project_id=project_id, declaration_id=declaration_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if not row or row.state != "CONFIRMED" or not reason or not reason.strip():
        raise AppError.conflict("GRAIN_REVOKE_INVALID", "需指定有效声明与撤销理由")
    if expected is not None:
        batch = _batch(db, project_id)
        table = db.scalar(
            select(ZoneBTableSnapshot)
            .filter_by(project_id=project_id, batch_id=batch.batch_id, table_fqn=row.table_fqn)
            .with_for_update()
        )
        if (
            expected_batch_id not in (None, batch.batch_id)
            or expected.get("table_fqn") != row.table_fqn
            or not _matches(expected, batch, table)
            or not _matches(expected, batch, row)
            or row.batch_id != batch.batch_id
            or row.scope_hash != batch.scope_hash
        ):
            raise AppError.conflict("GRAIN_SNAPSHOT_CHANGED", "快照已变更")
    _terminate(db, row, actor, reason.strip())
    return _result(row)


def list_grain_declarations(db, *, project_id, actor, database, table_name, state, page, page_size):
    _authorize(db, project_id, actor, False)
    batch = _batch(db, project_id)
    table = ZoneBTableSnapshot
    ranked = (
        select(
            Declaration.declaration_id,
            Declaration.table_fqn,
            Declaration.schema_core_hash,
            func.row_number()
            .over(partition_by=Declaration.table_fqn, order_by=Declaration.version.desc())
            .label("rank"),
        )
        .filter_by(project_id=project_id, batch_id=batch.batch_id, scope_hash=batch.scope_hash)
        .subquery()
    )
    query = (
        select(
            table.table_fqn,
            table.database_name,
            table.table_name,
            table.schema_core_hash,
            table.columns_json,
            table.grain_candidates_json,
            table.b3_etl_sql,
            Declaration,
        )
        .select_from(table)
        .outerjoin(
            ranked,
            (ranked.c.table_fqn == table.table_fqn)
            & (ranked.c.rank == 1)
            & (ranked.c.schema_core_hash == table.schema_core_hash),
        )
        .outerjoin(Declaration, Declaration.declaration_id == ranked.c.declaration_id)
        .where(table.project_id == project_id, table.batch_id == batch.batch_id)
    )
    if database:
        query = query.where(table.database_name == database)
    if table_name:
        query = query.where(table.table_name.contains(table_name, autoescape=True))
    if state:
        if state == "INVALID":
            query = query.where(Declaration.declaration_id.is_not(None))
        else:
            query = query.where(func.coalesce(Declaration.state, "UNCONFIRMED") == state)
        if state != "UNCONFIRMED":
            candidates = db.execute(query.with_only_columns(Declaration, table.columns_json))
            invalid = [
                row[0].declaration_id
                for row in candidates
                if _verified_columns(row[0], row) is None
            ]
            match = Declaration.declaration_id.in_(invalid)
            query = query.where(match if state == "INVALID" else ~match)
    total = db.scalar(query.with_only_columns(func.count())) or 0
    offset = (page - 1) * page_size
    pagination = dict(
        page=page,
        page_size=page_size,
        total=total,
        total_pages=(total + page_size - 1) // page_size if total > 0 else 0,
    )
    if offset >= total:
        return dict(items=[], **pagination)
    rows = db.execute(query.order_by(table.table_fqn).offset(offset).limit(page_size)).all()
    tasks = defaultdict(list)
    if rows:
        for output_fqn, b3_sql in db.execute(
            select(ZoneBTaskSnapshot.output_table_fqn, ZoneBTaskSnapshot.b3_redacted_sql)
            .filter_by(project_id=project_id, batch_id=batch.batch_id)
            .where(ZoneBTaskSnapshot.output_table_fqn.in_([t.table_fqn for t in rows]))
        ):
            if b3_sql:
                tasks[output_fqn].append(b3_sql)
    items = []
    for t in rows:
        row = t[-1]
        cols = json.loads(t.columns_json)
        names = {c["column_name"] for c in cols}
        item = _result(row) if row else dict(table_fqn=t.table_fqn, state="UNCONFIRMED")
        columns = _verified_columns(row, t, available_names=names) if row else []
        if columns is None:
            item.update(state="INVALID", error_code="GRAIN_DECLARATION_INVALID")
        items.append(
            dict(
                item,
                batch_id=batch.batch_id,
                scope_hash=batch.scope_hash,
                schema_core_hash=t.schema_core_hash,
                database_name=t.database_name,
                table_name=t.table_name,
                raw_grain_candidates=json.loads(t.grain_candidates_json),
                inferred_grain_candidates=infer_grain_candidates(
                    t, tasks[t.table_fqn], columns=cols
                ),
                columns=columns or [],
            )
        )
    return dict(items=items, **pagination)


def resolve_grain_proof(
    db,
    *,
    project_id,
    batch_id,
    table_fqn,
    scope_hash,
    schema_core_hash,
    raw_grain_candidates,
    frozen_proof=None,
    actor_user_id=None,
    declarations=None,
    permission="distill:manage",
) -> GrainProof | None:
    if not isinstance(raw_grain_candidates, list):
        return None
    if raw_grain_candidates:
        if frozen_proof is not None or not _valid(raw_grain_candidates, raw_grain_candidates):
            return None
        identity = [
            project_id,
            batch_id,
            table_fqn,
            scope_hash,
            schema_core_hash,
            "verified_b1",
            raw_grain_candidates,
        ]
        digest = sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()
        return GrainProof("verified_b1", raw_grain_candidates, grain_digest=digest)
    if frozen_proof is not None:
        if isinstance(frozen_proof, GrainProof):
            frozen_proof = vars(frozen_proof)
        if not isinstance(frozen_proof, dict) or not all(
            frozen_proof.get(k) for k in ("columns", "declaration_id", "grain_digest", "version")
        ):
            return None
        proof = dict(table_fqn=table_fqn, schema_core_hash=schema_core_hash)
        proof.update(frozen_proof, affected_refs=[table_fqn])
        manifest = dict(
            project_id=project_id,
            b_version=batch_id,
            scope_hash=scope_hash,
            grain_proofs={table_fqn: proof},
        )
        if frozen_proof.get("schema_core_hash", schema_core_hash) != schema_core_hash:
            return None
        if actor_user_id:
            authorize_grain_scope(
                db, project_id=project_id, actor_user_id=actor_user_id, permission=permission
            )
        if active_grain_blocks(db, project_id, manifest):
            return None
        return GrainProof(
            "verified_declaration",
            proof["columns"],
            proof["declaration_id"],
            proof["version"],
            proof["grain_digest"],
        )
    if declarations is None:
        declarations = load_grain_declarations(
            db,
            project_id,
            batch_id,
            scope_hash,
            [table_fqn],
            actor_user_id=actor_user_id,
            permission=permission,
        )
    row = declarations.get(table_fqn)
    if not row or (row.project_id, row.batch_id, row.scope_hash, row.schema_core_hash) != (
        project_id,
        batch_id,
        scope_hash,
        schema_core_hash,
    ):
        return None
    columns = _verified_columns(row, row)
    if columns is None or json.loads(row.grain_candidates_json) != []:
        return None
    return GrainProof(
        "verified_declaration", columns, row.declaration_id, row.version, row.grain_digest
    )


def load_grain_declarations(
    db, pid, batch, scope, names, *, actor_user_id=None, permission="distill:manage"
):
    """Read a single committed projection for ledger and SQL admission, without ORM autoflush."""
    if not names or _latest_import(db, pid) != (batch, scope):
        return {}
    query = (
        _declarations(pid, batch, scope)
        .add_columns(Declaration.grain_columns_json)
        .where(Declaration.table_fqn.in_(names))
    )
    if actor_user_id:
        try:
            authorize_grain_scope(
                db, project_id=pid, actor_user_id=actor_user_id, permission=permission
            )
        except AppError as exc:
            if exc.status_code != 403:
                raise
            # Keep native B1 eligibility independent of access to the declaration ledger.
            return {}
    elif db.get_bind().dialect.name == "postgresql":
        return {}
    rows = db.execute(query).all()
    return {r.table_fqn: r for r in rows}


def _declarations(pid, batch, scope):
    """Only the runtime projection may add columns beyond the builder grant."""
    d, t = Declaration, ZoneBTableSnapshot
    return (
        select(
            d.project_id,
            d.declaration_id,
            d.batch_id,
            d.table_fqn,
            d.scope_hash,
            d.schema_core_hash,
            d.grain_digest,
            d.version,
            t.columns_json,
            t.grain_candidates_json,
        )
        .join(
            t,
            (t.project_id == d.project_id)
            & (t.table_fqn == d.table_fqn)
            & (t.batch_id == d.batch_id)
            & (t.schema_core_hash == d.schema_core_hash),
        )
        .where(
            d.project_id == pid, d.batch_id == batch, d.scope_hash == scope, d.state == "CONFIRMED"
        )
    )


def grain_reason(pid, proof, ref):
    return f"粒度声明失效 · {pid}/{proof['declaration_id']}/{proof['version']}/{ref}"


def active_grain_blocks(db, project_id, manifest, *, authorized=True) -> dict[str, list[str]]:
    """Caller binds the transaction. Only the nine builder-readable columns are needed."""
    proofs = {
        name: proof
        for name, proof in manifest.get("grain_proofs", {}).items()
        if proof.get("source") != "verified_b1"
    }
    if not proofs:
        return {}
    live = {}
    latest = None
    if authorized:
        latest = _latest_import(db, project_id)
        query = _declarations(project_id, manifest["b_version"], manifest["scope_hash"])
        runtime = db.get_bind().dialect.name != "postgresql" or db.scalar(
            text("SELECT current_user = 'semantica_runtime'")
        )
        if runtime:
            query = query.add_columns(Declaration.grain_columns_json)
        rows = db.execute(
            query.where(
                Declaration.declaration_id.in_([p["declaration_id"] for p in proofs.values()])
            )
        )
        live = {r.declaration_id: r for r in rows}
    blocks = defaultdict(list)
    for name, proof in proofs.items():
        row = live.get(proof["declaration_id"])
        if (
            row
            and manifest["project_id"] == project_id
            and latest == (row.batch_id, row.scope_hash)
            and row.table_fqn == name == proof["table_fqn"]
            and row.schema_core_hash == proof["schema_core_hash"]
            and row.version == proof["version"]
            and json.loads(row.grain_candidates_json) == []
            and (not runtime or _verified_columns(row, row) == proof["columns"])
            and _valid(proof["columns"], _names(row))
            and row.grain_digest == proof["grain_digest"] == _digest(row, proof["columns"])
        ):
            continue
        for ref in proof["affected_refs"]:
            blocks[ref].append(grain_reason(project_id, proof, ref))
    return dict(blocks)


def _latest_import(db, pid):
    b = DtbPullBatch
    return db.execute(
        select(b.batch_id, b.scope_hash)
        .where(b.project_id == pid, b.status == "succeeded", b.snapshot_status == "imported")
        .order_by(b.created_at.desc(), b.batch_id.desc())
        .limit(1)
    ).first()
