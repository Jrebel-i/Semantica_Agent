"""Project-scoped, immutable grain evidence over a delivered Zone B snapshot."""

import json
import re
from collections import defaultdict
from dataclasses import dataclass
from hashlib import sha256
from uuid import uuid4

import sqlglot
from sqlalchemy import func, select, text
from sqlalchemy.orm import aliased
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
from semantica_agent.modules.semantics.physical_contracts import compute_grain_contract_hash

from .models import DtbPullBatch, DtbPullConfig, ZoneBTableSnapshot, ZoneBTaskSnapshot
from .publication import latest_delivered_batch, lock_project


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
        and all(isinstance(c, str) and c.strip() and c in available for c in columns)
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


def _contract(table, columns):
    return compute_grain_contract_hash(
        columns, json.loads(table.columns_json), json.loads(table.partition_columns_json)
    )


def _approved(config, scope):
    return (
        config.scope_hash == scope,
        config.approved_scope_hash == scope,
        config.baseline_pending.is_(False),
        config.scope_epoch >= 1,
    )


def _epoch(db, pid, scope):
    c = DtbPullConfig
    epoch = db.scalar(select(c.scope_epoch).where(c.project_id == pid, *_approved(c, scope)))
    if epoch is None:
        raise AppError.conflict("GRAIN_BATCH_UNAVAILABLE", "无法确认当前授权范围")
    return epoch


def _digest(row, columns, epoch):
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
    # Epoch one keeps the 0070 digest. Later epochs must also fence builder reads.
    if epoch != 1:
        identity.append(epoch)
    return sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()


def _authorize(db, pid, actor, write):
    from .usecases import _require_warehouse_project

    require_permission(actor, "knowledge:assets", project_id=pid)
    if write:
        lock_project(db, pid)
    _require_warehouse_project(db, pid, archived_message="归档项目不可管理粒度")
    authorize_grain_scope(db, project_id=pid, actor_user_id=actor.user.user_id, write=write)


def _batch(db, pid):
    batch = latest_delivered_batch(db, pid)
    if not batch:
        raise AppError.conflict("GRAIN_BATCH_UNAVAILABLE", "当前授权范围暂无已交付的数仓批次")
    return batch, _epoch(db, pid, batch.scope_hash)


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


def _continuous_scope(batch):
    """Match scope_reset_since, including ties in legacy batch timestamps."""
    d = Declaration
    origin, later = aliased(DtbPullBatch), aliased(DtbPullBatch)
    reset = select(1).where(
        later.project_id == origin.project_id,
        later.batch_id != origin.batch_id,
        later.created_at >= origin.created_at,
        later.status == "succeeded",
        later.scope_changed.is_(True),
    ).exists()
    return (d.batch_id == batch) | select(1).where(
        origin.project_id == d.project_id,
        origin.batch_id == d.batch_id,
        origin.scope_hash == d.scope_hash,
        ~reset,
    ).exists()


def _with_baseline(query):
    """Load the original contract in the same query, including for the limited builder role."""
    source = aliased(ZoneBTableSnapshot)
    d = Declaration
    return query.outerjoin(
        source,
        (source.project_id == d.project_id)
        & (source.batch_id == d.batch_id)
        & (source.table_fqn == d.table_fqn)
        & (source.schema_core_hash == d.schema_core_hash),
    ).add_columns(
        source.columns_json.label("original_columns"),
        source.partition_columns_json.label("original_partitions"),
    )


def _verified_columns(row, table, epoch, *, frozen=None, baseline=None):
    try:
        columns = json.loads(row.grain_columns_json) if frozen is None else frozen
        if (
            row.table_fqn != table.table_fqn
            or not _valid(columns, _names(table))
            or getattr(row, "scope_epoch", epoch) != epoch
            or row.grain_digest != _digest(row, columns, epoch)
        ):
            return None
        contract = _contract(table, columns)
        stored = getattr(row, "grain_contract_hash", None)
        if stored is not None and stored != contract:
            return None
        if row.schema_core_hash == getattr(table, "current_schema", table.schema_core_hash):
            return columns
        source = table if baseline is None else baseline
        original = compute_grain_contract_hash(
            columns, json.loads(source.original_columns), json.loads(source.original_partitions)
        )
        if original == contract:
            return columns
    except (TypeError, ValueError, KeyError, RecursionError, AttributeError):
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
    batch, epoch = _batch(db, project_id)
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
    history = (
        select(Declaration, _continuous_scope(batch.batch_id).label("continuous_scope"))
        .filter_by(project_id=project_id)
        .where(Declaration.table_fqn.in_(names))
        .order_by(Declaration.confirmed_at, Declaration.version, Declaration.declaration_id)
        .with_for_update(of=Declaration)
        .execution_options(populate_existing=True)
    )
    previous = {r[0].table_fqn: r for r in db.execute(_with_baseline(history))}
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
        try:
            contract = _contract(table, columns)
        except (ValueError, TypeError, KeyError, AttributeError):
            results.append(dict(table_fqn=name, error_code="GRAIN_COLUMNS_INVALID"))
            continue
        baseline = previous.get(name)
        prior = baseline[0] if baseline is not None else None
        if prior and prior.state == "CONFIRMED":
            verified = _verified_columns(prior, table, epoch, baseline=baseline)
            same_scope = (
                baseline.continuous_scope and prior.scope_hash == batch.scope_hash
                and prior.scope_epoch == epoch
            )
            if (
                same_scope
                and prior.batch_id == batch.batch_id
                and prior.schema_core_hash == table.schema_core_hash
                and verified is None
            ):
                results.append(dict(table_fqn=name, error_code="GRAIN_DECLARATION_INVALID"))
                continue
            if same_scope and verified == columns:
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
            scope_epoch=epoch,
            grain_contract_hash=contract,
            grain_columns_json=json.dumps(columns),
            business_meaning=item.get("business_meaning"),
            evidence_refs_json=json.dumps(item.get("evidence_refs", [])),
            confirmed_by_user_id=actor.user.user_id,
            confirmed_at=_utc_now(),
        )
        row.grain_digest = _digest(row, columns, epoch)
        db.add(row)
        _audit(db, row, actor)
        db.flush()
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
        batch, epoch = _batch(db, project_id)
        table = db.scalar(
            select(ZoneBTableSnapshot)
            .filter_by(project_id=project_id, batch_id=batch.batch_id, table_fqn=row.table_fqn)
            .with_for_update()
        )
        if (
            expected_batch_id not in (None, batch.batch_id)
            or expected.get("table_fqn") != row.table_fqn
            or not _matches(expected, batch, table)
            or row.scope_epoch != epoch
            or row.scope_hash != batch.scope_hash
        ):
            raise AppError.conflict("GRAIN_SNAPSHOT_CHANGED", "快照已变更")
    _terminate(db, row, actor, reason.strip())
    return _result(row)


def list_grain_declarations(db, *, project_id, actor, database, table_name, state, page, page_size):
    _authorize(db, project_id, actor, False)
    batch, epoch = _batch(db, project_id)
    table = ZoneBTableSnapshot
    ranked = (
        select(
            Declaration.declaration_id,
            Declaration.table_fqn,
            func.row_number()
            .over(
                partition_by=Declaration.table_fqn,
                order_by=(
                    Declaration.confirmed_at.desc(),
                    Declaration.version.desc(),
                    Declaration.declaration_id.desc(),
                ),
            )
            .label("rank"),
        )
        .filter_by(project_id=project_id, scope_hash=batch.scope_hash, scope_epoch=epoch)
        .where(_continuous_scope(batch.batch_id))
        .subquery()
    )
    query = (
        select(
            table.table_fqn,
            table.database_name,
            table.table_name,
            table.schema_core_hash,
            table.columns_json,
            table.partition_columns_json,
            table.grain_candidates_json,
            table.b3_etl_sql,
            Declaration,
        )
        .select_from(table)
        .outerjoin(
            ranked,
            (ranked.c.table_fqn == table.table_fqn) & (ranked.c.rank == 1),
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
            candidates = db.execute(_with_baseline(query))
            invalid = [
                t._mapping[Declaration].declaration_id
                for t in candidates
                if t._mapping[Declaration].state == "CONFIRMED"
                and _verified_columns(t._mapping[Declaration], t, epoch) is None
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
    rows = db.execute(
        _with_baseline(query).order_by(table.table_fqn).offset(offset).limit(page_size)
    ).all()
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
        row = t._mapping[Declaration]
        cols = json.loads(t.columns_json)
        item = _result(row) if row else dict(table_fqn=t.table_fqn, state="UNCONFIRMED")
        columns = _verified_columns(row, t, epoch) if row else []
        if columns is None and row.state == "CONFIRMED":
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
        if not _manual_proof(frozen_proof):
            return None
        proof = dict(table_fqn=table_fqn, schema_core_hash=schema_core_hash)
        proof.update(frozen_proof, affected_refs=["table:" + table_fqn])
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
    if not row or (row.project_id, row.current_batch, row.scope_hash, row.current_schema) != (
        project_id,
        batch_id,
        scope_hash,
        schema_core_hash,
    ):
        return None
    columns = _verified_columns(row, row, row.current_epoch)
    if columns is None or json.loads(row.grain_candidates_json) != []:
        return None
    return GrainProof(
        "verified_declaration", columns, row.declaration_id, row.version, row.grain_digest
    )


def load_grain_declarations(
    db, pid, batch, scope, names, *, actor_user_id=None, permission="distill:manage"
):
    """Read a single committed projection for ledger and SQL admission, without ORM autoflush."""
    if not names or latest_delivered_batch(db, pid) != (batch, scope):
        return {}
    query = (
        _declarations(pid, batch, scope)
        .add_columns(
            Declaration.grain_columns_json, Declaration.grain_contract_hash, Declaration.scope_epoch
        )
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
    d, t, c = Declaration, ZoneBTableSnapshot, DtbPullConfig
    return _with_baseline(
        select(
            d.project_id,
            d.declaration_id,
            d.batch_id,
            d.table_fqn,
            d.scope_hash,
            d.schema_core_hash,
            d.grain_digest,
            d.version,
            t.batch_id.label("current_batch"),
            t.schema_core_hash.label("current_schema"),
            c.scope_epoch.label("current_epoch"),
            t.columns_json,
            t.partition_columns_json,
            t.grain_candidates_json,
        )
        .join(
            t,
            (t.project_id == d.project_id) & (t.table_fqn == d.table_fqn) & (t.batch_id == batch),
        )
        .join(c, c.project_id == d.project_id)
        .where(
            d.project_id == pid,
            d.scope_hash == scope,
            d.state == "CONFIRMED",
            _continuous_scope(batch),
            *_approved(c, scope),
        )
    )


def _manual_proof(proof):
    return (
        isinstance(proof, dict)
        and proof.get("source") == "verified_declaration"
        and _valid(proof.get("columns"), proof.get("columns"))
        and all(
            isinstance(proof.get(k), str) and proof[k] for k in ("declaration_id", "grain_digest")
        )
        and type(proof.get("version")) is int
        and proof["version"] > 0
    )


def _native_proof(manifest, name, proof, nodes, snapshots):
    if (
        proof.get("source") != "verified_b1"
        or proof.get("table_fqn") != name
        or proof.get("declaration_id") is not None
        or proof.get("version") is not None
        or not _valid(proof.get("columns"), proof.get("columns"))
    ):
        return False
    schema = proof.get("schema_core_hash")
    if not isinstance(schema, str) or not schema.strip():
        return False
    node = nodes.get("table:" + name)
    if node is not None and (
        node.get("schema_core_hash") != schema
        or not isinstance(node.get("payload"), dict)
        or node["payload"].get("grain_candidates") != proof["columns"]
    ):
        return False
    if snapshots is None:
        if node is None:
            return False
    else:
        row = snapshots.get(name)
        if row is None or row.schema_core_hash != schema:
            return False
        try:
            if json.loads(row.grain_candidates_json) != proof["columns"]:
                return False
        except (TypeError, ValueError, RecursionError):
            return False
    native = resolve_grain_proof(
        None, project_id=manifest["project_id"], batch_id=manifest["b_version"],
        table_fqn=name, scope_hash=manifest["scope_hash"],
        schema_core_hash=proof.get("schema_core_hash"), raw_grain_candidates=proof["columns"],
    )
    return native.grain_digest == proof.get("grain_digest")


def _grain_dependencies(manifest):
    from ..builds.diff import _walk

    edges = defaultdict(set)

    def connect(ref, node):
        payload = node.get("payload") or {}
        table = node.get("table_ref") or payload.get("table_ref")
        if table:
            edges["table:" + table].add(ref)
        for parent in node.get("sources", []):
            edges[parent].add(ref)
        for key in ("depends_on_metrics", "expression_dependencies"):
            for parent in payload.get(key, []):
                edges[parent].add(ref)
        edges[ref].update(node.get("reverse_refs", []))

    for ref, item in manifest.get("evidence", {}).items():
        connect(ref, item)
    for node in manifest.get("graph", []):
        connect(node["id"], node)
    return lambda name: _walk(edges, ["table:" + name])


def _valid_affected_refs(refs):
    return (
        isinstance(refs, list)
        and bool(refs)
        and all(isinstance(ref, str) and ref.strip() == ref and ref for ref in refs)
        and len(set(refs)) == len(refs)
    )


def grain_reason(pid, proof, ref):
    return f"粒度声明失效 · {pid}/{proof.get('declaration_id')}/{proof.get('version')}/{ref}"


def active_grain_blocks(db, project_id, manifest, *, authorized=True) -> dict[str, list[str]]:
    """Caller binds the transaction. Only the nine builder-readable columns are needed."""
    proofs = {
        name: proof if isinstance(proof, dict) else {}
        for name, proof in manifest.get("grain_proofs", {}).items()
    }
    fallback = None

    def dependents(name):
        nonlocal fallback
        if fallback is None:
            fallback = _grain_dependencies(manifest)
        return fallback(name)

    def covers_dependents(name, proof):
        refs = proof.get("affected_refs")
        if not _valid_affected_refs(refs):
            return False
        quarantine = manifest.get("quarantine", {})
        evidence = manifest.get("evidence", {})
        required = {
            ref
            for ref in dependents(name)
            if ref != "table:" + name
            and ref not in quarantine
            and evidence.get(ref, {}).get("sql_eligible", True)
        } or {"table:" + name}
        return required <= set(refs)

    names = [name for name, p in proofs.items() if p.get("source") == "verified_b1"]
    if names and manifest.get("project_id") == project_id:
        nodes = {n["id"]: n for n in manifest.get("graph", [])}
        snapshots = None
        if db is not None:
            t = ZoneBTableSnapshot
            rows = db.execute(
                select(t.table_fqn, t.schema_core_hash, t.grain_candidates_json).where(
                    t.project_id == project_id,
                    t.batch_id == manifest["b_version"],
                    t.table_fqn.in_(names),
                )
            )
            snapshots = {row.table_fqn: row for row in rows}
        for name in names:
            if _native_proof(manifest, name, proofs[name], nodes, snapshots) and covers_dependents(
                name, proofs[name]
            ):
                del proofs[name]
    if not proofs:
        return {}
    live = {}
    ids = [p["declaration_id"] for p in proofs.values() if _manual_proof(p)]
    latest = (
        latest_delivered_batch(db, project_id) if db is not None and authorized and ids else None
    )
    if latest and latest.scope_hash == manifest.get("scope_hash"):
        pinned = aliased(ZoneBTableSnapshot)
        query = (
            _declarations(project_id, latest.batch_id, latest.scope_hash)
            .join(
                pinned,
                (pinned.project_id == Declaration.project_id)
                & (pinned.batch_id == manifest["b_version"])
                & (pinned.table_fqn == Declaration.table_fqn),
            )
            .join(
                DtbPullBatch,
                (DtbPullBatch.project_id == pinned.project_id)
                & (DtbPullBatch.batch_id == pinned.batch_id)
                & (DtbPullBatch.scope_hash == Declaration.scope_hash),
            )
            .add_columns(
                pinned.schema_core_hash.label("pinned_schema"),
                pinned.grain_candidates_json.label("pinned_candidates"),
                pinned.columns_json.label("pinned_columns"),
                pinned.partition_columns_json.label("pinned_partitions"),
            )
        )
        runtime = db.get_bind().dialect.name != "postgresql" or db.scalar(
            text("SELECT current_user = 'semantica_runtime'")
        )
        if runtime:
            query = query.add_columns(
                Declaration.grain_columns_json,
                Declaration.grain_contract_hash,
                Declaration.scope_epoch,
            )
        rows = db.execute(query.where(Declaration.declaration_id.in_(ids)))
        live = {r.declaration_id: r for r in rows}
    blocks = defaultdict(list)
    for name, proof in proofs.items():
        row = live.get(proof["declaration_id"]) if _manual_proof(proof) else None
        if (
            row
            and manifest["project_id"] == project_id
            and row.table_fqn == name == proof.get("table_fqn")
            and row.pinned_schema == proof.get("schema_core_hash")
            and row.version == proof["version"]
            and row.grain_digest == proof["grain_digest"]
            and _matches_frozen(row, proof, runtime)
            and covers_dependents(name, proof)
        ):
            continue
        refs = proof.get("affected_refs")
        targets = set(dependents(name))
        if _valid_affected_refs(refs):
            targets.update(refs)
        for ref in sorted(targets):
            blocks[ref].append(grain_reason(project_id, proof, ref))
    return dict(blocks)


def _matches_frozen(row, proof, runtime):
    verified = _verified_columns(
        row, row, row.current_epoch, frozen=None if runtime else proof["columns"]
    )
    if verified is None or verified != proof["columns"]:
        return False
    try:
        return (
            json.loads(row.grain_candidates_json) in ([], verified)
            and json.loads(row.pinned_candidates) == []
            and compute_grain_contract_hash(
                verified, json.loads(row.pinned_columns), json.loads(row.pinned_partitions)
            ) == _contract(row, verified)
        )
    except (TypeError, ValueError, KeyError, AttributeError, RecursionError):
        return False
