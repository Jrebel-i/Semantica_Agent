"""Two isolated S09 plans per evaluation question, confirmed and queued atomically."""

import json
from datetime import UTC, datetime

from sqlalchemy import select

from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory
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
        if state.engine.dialect.name == "sqlite":
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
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


def confirm(state, db, uid, run_id, token):
    """Caller holds the evaluation item and project locks through the commit."""
    run = db.get(ChatRun, run_id)
    if not run or run.user_id != uid:
        raise plans.stale()
    slots = [plans.gold_slot(run_id), plans.web_slot(run.session_id, run.message_id)]
    pair = [db.get(plans.QueryPlan, s, with_for_update=True) for s in slots]
    for plan in pair:
        _check(db, state, run, plan)
    if token != _card(run, *pair)["token"]:
        raise plans.stale()
    manifest = plans.submission_scope(db, state.settings, pair[0])
    for plan in pair:
        plans.verify_scope(plan, manifest)
    existing = {
        r.slot: r
        for r in db.scalars(select(execution.Execution).where(execution.Execution.slot.in_(slots)))
    }
    if existing:
        if len(existing) != 2 or any(existing[p.slot].validation != p.validation for p in pair):
            raise plans.stale()
        return [existing[s].query_exec_id for s in slots]
    _, marker = execution.personal(state.engine, state.settings, uid)
    return [
        execution.enqueue(db, p, marker, evaluation_settings=state.settings).query_exec_id
        for p in pair
    ]


def _snapshots(state, uid, ids):
    if len(ids) != 2 or ids[0] == ids[1]:
        raise plans.stale()
    with create_session_factory(state.engine)() as db:
        rows = [db.get(execution.Execution, key) for key in ids]
        if any(not row or row.user_id != uid for row in rows):
            raise plans.stale()
        run = None
        for row in rows:
            plan = db.get(plans.QueryPlan, row.slot)
            if (
                not plan
                or row.validation != plan.validation
                or row.project_id != plan.project_id
                or row.user_id != plan.user_id
            ):
                raise plans.stale()
            plans.require_active(db, plan)
            run = execution.require_evaluation(db, state.settings, plan)
        if [r.slot for r in rows] != [
            plans.gold_slot(run.run_id),
            plans.web_slot(run.session_id, run.message_id),
        ]:
            raise plans.stale()
        if any(r.status not in ("queued", "polling", "submitting", "completed") for r in rows):
            raise AppError(status_code=409, code="EVAL_QUERY_FAILED", message="评测取数未成功")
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


def compare_results(state, uid, ids, gold: Gold):
    from contextlib import ExitStack

    import pyarrow.parquet as pq

    from semantica_agent.modules.query.result_export import _rows

    snapshots = _snapshots(state, uid, ids)
    if snapshots is None:
        return None
    with ExitStack() as stack:
        files = []
        try:
            for key, m in zip(ids, snapshots, strict=True):
                stream = stack.enter_context(
                    result_store.verified_file(state.settings, key, m, "parquet")
                )
                file = stack.enter_context(pq.ParquetFile(stream))
                if file.metadata.num_rows != m["rows"] or file.schema_arrow.names != m["columns"]:
                    raise result_store.invalid()
                files.append(file)
            result = compare(
                gold,
                snapshots[0]["columns"],
                _rows(files[0]),
                snapshots[1]["columns"],
                _rows(files[1]),
            )
        except (OSError, ValueError, TypeError, KeyError, ArithmeticError) as exc:
            raise result_store.invalid() from exc
    if _snapshots(state, uid, ids) != snapshots:
        raise plans.stale()
    return result
