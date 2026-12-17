"""Consume the Web grant at its original MCP session and retrieve only verified files."""

import hashlib
import time
from typing import Literal

from fastapi import Request
from fastapi.responses import StreamingResponse
from sqlalchemy import select

from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.builds.policy import digest
from semantica_agent.modules.iam.models import AuthAuditLog
from semantica_agent.modules.iam.usecases import _as_utc, _utc_now
from semantica_agent.modules.jobs.usecases import run_claimed_job
from semantica_agent.modules.mcp.router import authenticate
from semantica_agent.modules.mcp.turn import HEADER as TURN_HEADER
from semantica_agent.modules.projects.models import Project

from . import execution, plans, result_store
from .cli_plans import check_grant, router
from .result_export import _chunks, quarantine


def missing():
    return AppError(
        status_code=404, code="CLI_QUERY_NOT_FOUND", message="未找到当前会话的计划或结果"
    )


def _session(request, pid):
    headers = request.headers
    if TURN_HEADER in headers or "origin" in headers or len(headers.getlist("mcp-session-id")) != 1:
        raise AppError(status_code=403, code="CLI_SESSION_REQUIRED", message="需要原始 CLI 会话")
    actor = authenticate(request, pid, "knowledge_and_query")
    return actor, hashlib.sha256(headers["mcp-session-id"].encode()).hexdigest()


def _match(db, identity, *, lock=False, allow_pending=False):
    actor, sid = identity
    p = plans.QueryPlan
    stmt = select(p).where(
        p.user_id == actor.owner_user_id, p.project_id == actor.project_id, p.mcp_session == sid
    )
    if lock:
        if db.get_bind().dialect.name == "sqlite":
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        db.get(Project, actor.project_id, with_for_update=True)
        stmt = stmt.with_for_update()
    matches = list(db.scalars(stmt.limit(2)))
    if len(matches) != 1:
        raise missing()
    plan = matches[0]
    if (
        not plan.cli_request
        or plan.cli_request["sa_id"] != actor.sa_id
        or (not plan.validation and not (allow_pending and plan.cli_request.get("physical")))
    ):
        raise missing()
    return plan


def _file(factory, state, key, manifest, fmt):
    try:
        return result_store.verified_file(state.settings, key, manifest, fmt)
    except (AppError, FileNotFoundError, ValueError, KeyError) as exc:
        quarantine(factory, key, manifest)
        raise result_store.invalid() from exc
    except OSError as exc:
        raise result_store.invalid() from exc


def _verify(db, state, identity, key, stage):
    _, marker = execution.personal(state.engine, state.settings, identity[0].owner_user_id)
    plan = _match(db, identity, lock=True)
    row = db.get(execution.Execution, key)
    if not row or row.slot != plan.slot:
        raise missing()
    if row.credential_digest != marker:
        raise plans.stale()
    check_grant(db, plan, row)
    plans.verify_submission(db, state.settings, plan)
    if row.status != "completed":
        raise AppError(
            status_code=409, code=row.error_code or "QUERY_IN_PROGRESS", message="查询尚未完成"
        )
    if not row.result_expires_at or _as_utc(row.result_expires_at) <= _utc_now():
        raise AppError(status_code=410, code="QUERY_RESULT_EXPIRED", message="个人结果已过期")
    if not row.result_manifest or row.result_manifest["rows"] != row.row_count:
        raise result_store.invalid()
    execution.audit(db, row, stage, "authorized")
    return row


def execute(request, pid, args):
    state = request.app.state
    factory = create_session_factory(state.engine)
    identity = _session(request, pid)
    with factory.begin() as db:
        plan = _match(db, identity, lock=True, allow_pending=True)
        v = plan.validation or plan.cli_request["physical"]
        changed = args["dialect"] != v["dialect"] or digest(args["sql"]) not in {
            plan.cli_request["input_digest"],
            digest(v["sql"]),
        }
        if changed:
            plan.validation = None
            plan.cli_request = None
        else:
            if not plan.validation:
                raise missing()
            check_grant(db, plan)
            db.expunge(plan)
    if changed:
        raise plans.stale()
    plans.recheck(state, plan)
    _, marker = execution.personal(state.engine, state.settings, plan.user_id)
    with factory.begin() as db:
        live = _match(db, identity, lock=True)
        if live.revision != plan.revision or live.cli_request.get("credential") != marker:
            raise plans.stale()
        check_grant(db, live)
        plans.verify_submission(db, state.settings, live)
        prior = execution._prior(
            state.settings,
            db,
            live,
            execution.Confirmation(version=v["version"], sha256=v["sha256"]),
        )
        row = (
            db.get(execution.Execution, prior.query_exec_id)
            if prior
            else execution.enqueue(db, live, marker)
        )
        key, job, status = row.query_exec_id, row.job_id, row.status
    if status in ("queued", "polling", "submitting"):
        run_claimed_job(state.engine, job, settings=state.settings)
        deadline = time.monotonic() + min(30, state.settings.dtb_pull_deadline_seconds)
        while time.monotonic() < deadline:
            from semantica_agent.modules.jobs.models import BackgroundJob

            with factory() as db:
                if db.get(BackgroundJob, job).state != "running":
                    break
            time.sleep(0.2)
    with factory.begin() as db:
        manifest = _verify(
            db, state, _session(request, pid), key, "cli_check_files"
        ).result_manifest
    for fmt in ("csv", "parquet"):
        with _file(factory, state, key, manifest, fmt):
            pass
    with factory.begin() as db:
        row = _verify(db, state, _session(request, pid), key, "cli_result")
        if row.result_manifest != manifest:
            raise result_store.invalid()
        audit_id = db.scalar(
            select(AuthAuditLog.audit_id).where(
                AuthAuditLog.action == "query_complete",
                AuthAuditLog.session_id == key,
                AuthAuditLog.actor_user_id == row.user_id,
            )
        )
        if not audit_id:
            raise result_store.invalid()
        view = execution._view(state.settings, row)
        m = row.result_manifest
        return dict(
            status="succeeded",
            **(
                {"notice": "仅核对物理数据，未核验业务口径"}
                if v["request_type"] == "physical_check"
                else {}
            ),
            request_type=v["request_type"],
            target_refs=v["target_refs"],
            query_exec_id=key,
            total_rows=row.row_count,
            elapsed_ms=view.elapsed_ms,
            workspace_result_csv=f"/workspace/results/{key}.csv",
            workspace_result_parquet=f"/workspace/results/{key}.parquet",
            csv_sha256=m["csv"],
            parquet_sha256=m["parquet"],
            audit_log_id=audit_id,
            columns=[dict(name=c, type=t) for c, t in zip(m["columns"], m["types"], strict=True)],
            preview_rows=m["preview"],
        )


@router.get("/queries/{query_exec_id}/workspace")
def workspace(
    request: Request, query_exec_id: str, project_id: str, format: Literal["csv", "parquet"]
):
    state = request.app.state
    factory = create_session_factory(state.engine)

    def verified():
        identity = _session(request, project_id)
        with factory.begin() as db:
            return _verify(
                db, state, identity, query_exec_id, "cli_workspace_" + format
            ).result_manifest

    manifest = verified()
    stream = _file(factory, state, query_exec_id, manifest, format)
    try:
        if verified() != manifest:
            raise result_store.invalid()
        size = stream.seek(0, 2)
        stream.seek(0)
        return StreamingResponse(
            _chunks(stream),
            media_type="text/csv" if format == "csv" else "application/vnd.apache.parquet",
            headers={
                "Content-Disposition": f'attachment; filename="{query_exec_id}.{format}"',
                "X-Query-Exec-Id": query_exec_id,
                "Content-Length": str(size),
                "X-Content-SHA256": manifest[format],
                "Cache-Control": "no-store",
            },
        )
    except BaseException:
        stream.close()
        raise
