"""Two isolated S09 plans per evaluation question, confirmed and queued atomically."""

import json
from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import select

from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import begin_sqlite_write, create_session_factory, database_session
from semantica_agent.modules.builds.policy import digest
from semantica_agent.modules.chat.models import ChatRun
from semantica_agent.modules.iam.usecases import _as_utc, _utc_now
from semantica_agent.modules.query import execution, plans, result_store

from .gold import Gold
from .scoring import compare


def _check(db, state, run, plan):
    if not plan or execution.require_evaluation(db, state.settings, plan).run_id != run.run_id:
        raise plans.stale()
    plans.require_active(db, plan)
    if plan.validation["expires_at"] <= _utc_now().timestamp():
        raise plans.stale()


def _card(run, expected, actual):
    left, right = expected.validation, actual.validation
    key = [
        run.user_id,
        run.project_id,
        run.run_id,
        run.context_manifest["evaluation_data_version"],
        left,
        right,
    ]
    return dict(
        candidate_sql=right["sql"],
        gold_sql=left["sql"],
        dialect=run.dialect,
        token=digest(json.dumps(key, sort_keys=True)),
        expires_at=datetime.fromtimestamp(
            min(left["expires_at"], right["expires_at"]), UTC
        ).isoformat(),
    )


def prepare(state, run, gold: Gold):
    """Keep the original candidate immutable. No credential or job is needed for review."""
    if (
        not gold.gold_sql
        or not gold.comparison
        or (run.content, run.dialect) != (gold.question, gold.dialect)
    ):
        raise plans.stale()
    factory = create_session_factory(state.engine)
    slot = plans.web_slot(run.session_id, run.message_id)
    with factory() as db:
        actual = db.get(plans.QueryPlan, slot)
        _check(db, state, run, actual)
        db.expunge(actual)
    plans.recheck(state, actual)
    candidate = plans.QueryPlan(
        slot=plans.gold_slot(run.run_id),
        chat_session=run.session_id,
        message_id=run.message_id,
        project_id=run.project_id,
        user_id=run.user_id,
        release_id=run.release_id,
        selected_refs=actual.selected_refs,
    )
    plans.evaluate(state, candidate, gold.gold_sql, gold.dialect)
    if not candidate.validation:
        raise plans.stale()
    with factory.begin() as db:
        begin_sqlite_write(db)
        live = db.get(plans.QueryPlan, slot, with_for_update=True)
        _check(db, state, run, live)
        if live.validation != actual.validation:
            raise plans.stale()
        expected = db.get(plans.QueryPlan, candidate.slot)
        if expected is None:
            db.add(candidate)
            expected = candidate
        elif expected.validation["sql"] != candidate.validation["sql"]:
            raise plans.stale()
        _check(db, state, run, expected)
        return _card(run, expected, live)


def _slots(run):
    return [plans.gold_slot(run.run_id), plans.web_slot(run.session_id, run.message_id)]


def _saved_pair(db, uid, keys, *, replay=False):
    """Replay by plan slot. Comparison reads both frozen plans by execution ID."""
    if len(keys) != 2 or keys[0] == keys[1]:
        raise plans.stale()
    job = execution.Execution
    lookup = job.slot if replay else job.query_exec_id
    saved = {}
    for key, row, plan in db.execute(
        select(lookup, job, plans.QueryPlan).join(plans.QueryPlan).where(lookup.in_(keys))
    ):
        if (
            key in saved
            or row.user_id != uid
            or row.user_id != plan.user_id
            or row.project_id != plan.project_id
            or row.release_id != plan.release_id
            or not plan.validation
            or row.version != plan.validation.get("version")
            or row.validation != plan.validation
        ):
            raise plans.stale()
        saved[key] = row, plan
    if replay and not saved:
        return []
    if len(saved) != 2:
        raise plans.stale()
    return [saved[key] for key in keys]


def confirm(state, db, uid, run_id, token):
    """Caller holds the evaluation item and project locks through the commit."""
    run = db.get(ChatRun, run_id)
    if not run or run.user_id != uid:
        raise plans.stale()
    slots = _slots(run)
    pair = [db.get(plans.QueryPlan, s, with_for_update=True) for s in slots]
    for plan in pair:
        _check(db, state, run, plan)
    if token != _card(run, *pair)["token"]:
        raise plans.stale()
    tables = plans.frozen_tables(pair[0]) | plans.frozen_tables(pair[1])
    scope = plans.submission_scope(db, state.settings, pair[0], tables=tables)
    for plan in pair:
        plans.verify_scope(plan, scope)
    if saved := _saved_pair(db, uid, slots, replay=True):
        return [row.query_exec_id for row, _ in saved]
    _, marker = execution.personal(state.engine, state.settings, uid)
    return [
        execution.enqueue(db, p, marker, evaluation_settings=state.settings).query_exec_id
        for p in pair
    ]


def _snapshots(state, uid, ids, turn_id=None):
    with database_session(state.engine) as db:
        saved = _saved_pair(db, uid, ids)
        for _, plan in saved:
            plans.require_active(db, plan)
            run = execution.require_evaluation(db, state.settings, plan)
            if turn_id is not None and run.run_id != turn_id:
                raise plans.stale()
        rows = [row for row, _ in saved]
        if [r.slot for r in rows] != _slots(run):
            raise plans.stale()
        if any(r.status not in (*execution.IN_PROGRESS, "completed") for r in rows):
            raise AppError.conflict("EVAL_QUERY_FAILED", "评测取数未成功")
        if any(r.status != "completed" for r in rows):
            return None
        if any(
            not r.result_manifest
            or not r.result_expires_at
            or _as_utc(r.result_expires_at) <= _utc_now()
            or r.row_count != r.result_manifest["rows"]
            for r in rows
        ):
            raise result_store.invalid()
        return [r.result_manifest for r in rows]


def compare_results(state, uid, ids, gold: Gold, *, turn_id=None):
    from contextlib import ExitStack

    import pyarrow.parquet as pq

    from semantica_agent.modules.query.result_export import _rows

    def restore_numbers(rows, names):
        for row in rows:
            for name in names:
                if row[name] is not None:
                    row[name] = Decimal(row[name])
            yield row

    snapshots = _snapshots(state, uid, ids, turn_id)
    if snapshots is None:
        return None
    with ExitStack() as stack:
        results = []
        try:
            for key, m in zip(ids, snapshots, strict=True):
                stream = stack.enter_context(
                    result_store.verified_file(state.settings, key, m, "parquet")
                )
                file = stack.enter_context(pq.ParquetFile(stream))
                if file.metadata.num_rows != m["rows"] or file.schema_arrow.names != m["columns"]:
                    raise result_store.invalid()
                rows = _rows(file)
                if "numeric_text" in m:
                    names = m["numeric_text"]
                    fields = {f.name for f in file.schema_arrow if str(f.type) == "string"}
                    if (
                        not isinstance(names, list)
                        or not names
                        or len(set(names) & fields) != len(names)
                    ):
                        raise result_store.invalid()
                    rows = restore_numbers(rows, names)
                results.append(rows)
            result = compare(
                gold,
                snapshots[0]["columns"],
                results[0],
                snapshots[1]["columns"],
                results[1],
            )
        except (OSError, ValueError, TypeError, KeyError, ArithmeticError) as exc:
            raise result_store.invalid() from exc
    if _snapshots(state, uid, ids, turn_id) != snapshots:
        raise plans.stale()
    return result
