"""One opt-in, project-scoped scan. Run periodically from a trusted CronJob."""

import argparse
from datetime import timedelta
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import SQLAlchemyError

from semantica_agent.config import get_settings
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_db_engine, database_session
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.usecases import _utc_now, resolve_job_actor

from .feedback import digest
from .scans import HistoryRecord, HistoryWindow, ScanWindow, Window, run_scan


class SqlFeed(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project_id: str
    source: Literal["report", "dtb_audit"]
    records: list[HistoryRecord] = Field(min_length=1, max_length=100, repr=False)


def run_once(
    engine,
    settings,
    *,
    project_id,
    user_id,
    source,
    authorized,
    feed=None,
    days=7,
    limit=100,
    min_frequency=1,
    discovery=False,
):
    end = _utc_now()
    if not 1 <= days <= 90:
        raise ValueError
    window = ScanWindow(
        start=end - timedelta(days=days), end=end, limit=limit, authorized=authorized
    )
    with database_session(engine) as db:
        actor = resolve_job_actor(db, user_id=user_id, project_id=project_id, job_id="source_scan")
        for permission in ("distill:manage", "ask:chat"):
            require_permission(actor, permission, project_id=project_id)
    if source == "interaction":
        if feed is not None or discovery or min_frequency != 1:
            raise ValueError
        payload = Window(**window.model_dump(), mode="interaction")
        return run_scan(engine, settings, project_id, user_id, payload, "conversation")
    if not feed or source not in ("report", "dtb_audit"):
        raise ValueError
    with feed.open("rb") as stream:
        raw = stream.read(1048577)
    if len(raw) > 1048576:
        raise ValueError
    batch = SqlFeed.model_validate_json(raw)
    if batch.project_id != project_id or batch.source != source:
        raise ValueError
    # Provider IDs are unique only within their own audit stream.
    for record in batch.records:
        record.source_id = digest(source, record.source_id)
    payload = HistoryWindow(
        **window.model_dump(),
        min_frequency=min_frequency,
        records=batch.records,
        mode="discovery" if discovery else "mapped",
    )
    return run_scan(engine, settings, project_id, user_id, payload, "coldstart", origin=source)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--project-id", required=True)
    parser.add_argument("--user-id", required=True)
    parser.add_argument("--authorized", action="store_true", required=True)
    parser.add_argument("--source", choices=("interaction", "report", "dtb_audit"), required=True)
    parser.add_argument("--feed", type=Path)
    parser.add_argument("--days", type=int, default=7)
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument("--min-frequency", type=int, default=1)
    parser.add_argument("--discovery", action="store_true", help="Collect B-zone templates only")
    args = parser.parse_args()
    settings = get_settings()
    engine = create_db_engine(settings.database_url)
    try:
        report = run_once(engine, settings, **vars(args))
    except (AppError, ValueError, OSError, SQLAlchemyError):
        parser.exit(1, "扫描失败，请核对授权、发布、时间窗及来源文件。\n")
    finally:
        engine.dispose()
    print(report.model_dump_json())
    return int(bool(report.failed or report.budget_blocked))


if __name__ == "__main__":
    raise SystemExit(main())
