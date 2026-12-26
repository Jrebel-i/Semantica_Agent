"""Authenticated Web export of a single retained personal execution."""

import csv
import json
from io import TextIOWrapper
from tempfile import TemporaryFile
from typing import Literal

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from semantica_agent.core.errors import AppError
from semantica_agent.core.request_context import resolve_project_scope
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.dependencies import require_actor
from semantica_agent.modules.iam.usecases import _as_utc, _utc_now
from semantica_agent.modules.projects.models import Project

from . import execution, result_store
from .execution import Execution, ResultCleanup, schedule_removal

PHYSICAL_NOTICE = "仅核对物理数据，未核验业务口径"

router = APIRouter(prefix="/api/v1/chat/queries", tags=["chat"])
MIME = {
    "csv": "text/csv",
    "json": "application/json",
    "parquet": "application/vnd.apache.parquet",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}


def _authorize(db, actor, key, pid, stage, outcome):
    row = db.get(Execution, key)
    if not row or row.user_id != actor.user.user_id or (pid and row.project_id != pid):
        raise AppError.not_found("QUERY_NOT_FOUND", "未找到结果")
    execution._owned_plan(db, row.user_id, row.slot, row.project_id)
    require_permission(actor, "ask:chat", project_id=row.project_id)
    project = db.get(Project, row.project_id)
    if not project or project.project_type != "warehouse" or project.status != "active":
        raise AppError.forbidden("QUERY_PROJECT_INACTIVE", "项目不可用")
    if row.result_expires_at and _as_utc(row.result_expires_at) <= _utc_now():
        raise AppError(status_code=410, code="QUERY_RESULT_EXPIRED", message="结果已过期")
    if (
        row.status != "completed"
        or not row.result_expires_at
        or not row.result_manifest
        or row.result_manifest.get("rows") != row.row_count
    ):
        raise result_store.invalid()
    execution.audit(db, row, stage, outcome)
    return row.result_manifest, row.validation.get("request_type") == "physical_check"


def quarantine(factory, query_exec_id, manifest):
    with factory.begin() as db:
        row = db.get(Execution, query_exec_id, with_for_update=True)
        if row and row.result_manifest == manifest:
            row.status = "failed"
            row.error_code = "QUERY_RESULT_INVALID"
            row.updated_at = _utc_now()
            execution.audit(db, row, "export", "invalid")


def _rows(file, *, named=True):
    """Evaluation needs named, mutable rows. Exports have already verified column order."""
    for batch in file.iter_batches(batch_size=2048, use_threads=named):
        if named:
            yield from batch.to_pylist()
        else:
            yield from zip(*(column.to_pylist() for column in batch.columns), strict=True)


def _limit():
    return AppError.invalid("QUERY_EXPORT_LIMIT", "超出 Excel 格式容量，请改用 CSV 或 JSON")


def _excel(out, columns, file, physical):
    import xlsxwriter

    if file.metadata.num_rows + int(physical) >= 1048576 or len(columns) > 16384:
        raise _limit()
    with xlsxwriter.Workbook(
        out, {"constant_memory": True, "strings_to_formulas": False, "strings_to_urls": False}
    ) as book:
        sheet = book.add_worksheet("Result")

        def write(index, values):
            for pos, value in enumerate(values):
                if value is not None and sheet.write_string(index, pos, str(value)) != 0:
                    raise _limit()

        if physical:
            sheet.write_string(0, 0, PHYSICAL_NOTICE)
        write(int(physical), columns)
        for index, row in enumerate(_rows(file, named=False), 1 + int(physical)):
            write(index, row)


def _convert(out, fmt, settings, key, manifest, physical):
    import pyarrow.parquet as pq

    with (
        result_store.verified_file(settings, key, manifest, "parquet") as source,
        pq.ParquetFile(source) as file,
    ):
        columns = manifest["columns"]
        if file.metadata.num_rows != manifest["rows"] or file.schema_arrow.names != columns:
            raise result_store.invalid()
        if fmt == "xlsx":
            _excel(out, columns, file, physical)
        elif fmt == "csv":
            out.write((PHYSICAL_NOTICE + "\r\n" if physical else "").encode("utf-8-sig"))
            if result_store.copy_csv(settings, key, manifest, out):
                return
            text = TextIOWrapper(out, encoding="utf-8", newline="")
            writer = csv.writer(text)
            writer.writerow(map(result_store.csv_cell, columns))
            writer.writerows(map(result_store.csv_cell, row) for row in _rows(file, named=False))
            text.detach()
        else:
            if physical:
                out.write(('{"notice":"' + PHYSICAL_NOTICE + '","rows":').encode())
            out.write(b"[")
            encode = json.JSONEncoder(ensure_ascii=False).encode
            keys = [encode(name) + ": " for name in columns]
            for i, row in enumerate(_rows(file, named=False)):
                if i:
                    out.write(b",")
                fields = [
                    key + ("null" if value is None else encode(str(value)))
                    for key, value in zip(keys, row, strict=True)
                ]
                out.write(("{" + ", ".join(fields) + "}").encode())
            out.write(b"]}" if physical else b"]")


def _chunks(out):
    with out:
        while block := out.read(65536):
            yield block


def download(stream, key, fmt, digest, *, workspace=False):
    size = stream.seek(0, 2)
    stream.seek(0)
    name = key if workspace else "query-" + key
    return StreamingResponse(
        _chunks(stream),
        media_type=MIME[fmt],
        headers={
            "Content-Disposition": f'attachment; filename="{name}.{fmt}"',
            "Content-Length": str(size),
            "X-Content-SHA256": digest,
            "X-Query-Exec-Id": key,
            "Cache-Control": "no-store" if workspace else "private, no-store",
        },
    )


@router.get("/{query_exec_id}/export")
def export_query(
    request: Request,
    query_exec_id: str,
    format: Literal["csv", "json", "xlsx"],
    project_id: str | None = None,
):
    state = request.app.state
    factory = create_session_factory(state.engine)
    pid = resolve_project_scope(request, project_id)

    def authorize(stage, outcome):
        actor = require_actor(request, project_id=pid)
        with factory.begin() as db:
            return _authorize(db, actor, query_exec_id, pid, stage, outcome)

    try:
        manifest, physical = authorize("export", "authorized")
        out = TemporaryFile()
        try:
            try:
                _convert(out, format, state.settings, query_exec_id, manifest, physical)
            except (AppError, FileNotFoundError, ValueError) as exc:
                if isinstance(exc, AppError) and exc.code != "QUERY_RESULT_INVALID":
                    raise
                quarantine(factory, query_exec_id, manifest)
                raise result_store.invalid() from exc
            digest = result_store.checksum(out)
            if authorize("export_" + format, "prepared") != (manifest, physical):
                raise result_store.invalid()
            return download(out, query_exec_id, format, digest)
        except BaseException:
            out.close()
            raise
    except (RuntimeError, SQLAlchemyError) as exc:
        raise AppError.unavailable("QUERY_AUDIT_FAILED", "暂时无法登记下载审计") from exc
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise result_store.invalid() from exc


def expire(engine, settings):
    with create_session_factory(engine).begin() as db:
        rows = list(
            db.scalars(
                select(Execution)
                .where(
                    Execution.result_expires_at <= _utc_now(),
                    Execution.result_manifest.is_not(None),
                )
                .limit(100)
                .with_for_update(skip_locked=True)
            )
        )
        for row in rows:
            schedule_removal(db, row.query_exec_id, row.result_manifest)
            row.result_manifest = None
            row.analysis = None
    cleanup(engine, settings)


def cleanup(engine, settings, tokens=None):
    from datetime import timedelta

    factory = create_session_factory(engine)
    stmt = select(ResultCleanup).where(ResultCleanup.due <= _utc_now())
    if tokens:
        stmt = stmt.where(ResultCleanup.token.in_(tokens))
    with factory() as db:
        pending = list(db.scalars(stmt.order_by(ResultCleanup.due).limit(100)))
    for item in pending:
        try:
            result_store.remove(settings, item.query_exec_id, {"token": item.token})
        except OSError:
            with factory.begin() as db:
                row = db.get(ResultCleanup, item.token)
                if row:
                    row.due = _utc_now() + timedelta(minutes=1)
        else:
            with factory.begin() as db:
                db.execute(
                    ResultCleanup.__table__.delete().where(ResultCleanup.token == item.token)
                )
