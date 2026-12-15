"""Authorized offline scans. Retain source receipts, never submitted SQL or result rows."""

from collections import defaultdict
from datetime import datetime, timedelta
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import JSON, DateTime, Index, String, select, update
from sqlalchemy.orm import Mapped, mapped_column

from semantica_agent.core.envelope import ApiEnvelope
from semantica_agent.core.errors import AppError
from semantica_agent.db.base import Base
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.builds.usecases import current_id
from semantica_agent.modules.builds.views import read_release
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.usecases import _utc_now
from semantica_agent.modules.projects.models import Project

from . import feedback, sql_history
from .feedback_router import authorized, reply

ScanChannel = Literal["conversation", "coldstart"]


class Window(BaseModel):
    model_config = ConfigDict(extra="forbid")
    start: AwareDatetime
    end: AwareDatetime
    limit: int = Field(strict=True, ge=1, le=100)
    authorized: bool = Field(strict=True)

    @model_validator(mode="after")
    def check_scope(self):
        if not self.authorized or not timedelta(0) < self.end - self.start <= timedelta(days=90):
            raise ValueError("请授权并选择最多 90 天的有效时间窗")
        return self


class HistoryRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    occurred_at: AwareDatetime
    dialect: Literal["Presto", "Doris"]
    sql: str = Field(min_length=1, max_length=8000, repr=False)


class HistoryWindow(Window):
    min_frequency: int = Field(strict=True, ge=1, le=100)
    records: list[HistoryRecord] = Field(min_length=1, max_length=100, repr=False)


class ScanReport(BaseModel):
    scan_id: str
    channel: ScanChannel
    start: datetime
    end: datetime
    created_at: datetime
    release_id: str
    scanned: int = 0
    deduplicated: int = 0
    queued: int = 0
    drafted: int = 0
    failed: int = 0
    skipped: int = 0
    failures: list[str] = Field(default_factory=list)


class Scan(Base):
    __tablename__ = "source_scans"
    __table_args__ = (Index("ix_source_scan_recent", "project_id", "channel", "created_at"),)
    scan_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64))
    channel: Mapped[str] = mapped_column(String(16))
    user_id: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    receipt: Mapped[dict] = mapped_column(JSON)


class BoundedScan(APIRoute):
    def get_route_handler(self):
        original = super().get_route_handler()

        async def limited(request):
            if request.method == "POST":
                sizes = request.headers.getlist("content-length")
                if (
                    len(sizes) != 1
                    or not sizes[0].isascii()
                    or not sizes[0].isdigit()
                    or len(sizes[0]) > 7
                    or int(sizes[0]) > 1048576
                    or "transfer-encoding" in request.headers
                ):
                    raise AppError(
                        status_code=413, code="SCAN_LIMIT", message="扫描请求上限为 1 MiB"
                    )
            try:
                return await original(request)
            except RequestValidationError:
                raise AppError(
                    status_code=422,
                    code="SCAN_INVALID",
                    message="请检查授权、时间窗、数量和输入格式",
                ) from None

        return limited


router = APIRouter(
    prefix="/api/v1/distillation/{project_id}", tags=["distillation"], route_class=BoundedScan
)


def _templates(payload, manifest, report):
    groups = defaultdict(dict)
    seen = set()
    for index, item in enumerate(payload.records, 1):
        if not payload.start <= item.occurred_at < payload.end:
            report.skipped += 1
            continue
        report.scanned += 1
        key = "sql:" + feedback.digest(item.source_id)[:48]
        if key in seen:
            report.deduplicated += 1
            continue
        try:
            hint = sql_history.extract(item.sql, item.dialect, manifest)
            feedback.checked(hint.summary, 400)
            for term in hint.terms:
                feedback.checked(term, 120)
            for table in hint.tables:
                feedback.checked(table, 160)
        except (AppError, ValueError):
            report.failed += 1
            report.failures.append(f"第 {index} 条未通过只读语法或映射校验")
            continue
        seen.add(key)
        groups[hint.template_hash][key] = hint
    return sorted(groups.items(), key=lambda pair: (-len(pair[1]), pair[0]))


def _sql(db, scope, payload, groups, report, existing):
    issued = set()
    for template, records in groups:
        fresh = {ref: hint for ref, hint in records.items() if ref not in existing}
        report.deduplicated += len(records) - len(fresh)
        records = fresh
        if len(records) < payload.min_frequency:
            report.skipped += len(records)
            continue
        for ref, hint in records.items():
            if len(issued) >= payload.limit and template not in issued:
                report.skipped += 1
                continue
            row = feedback.record(
                db,
                **scope,
                ref=ref,
                question=hint.summary,
                reason="历史模板只提供线索，常量已移除，业务条件需独立证据。",
                missing=hint.terms,
                tables=hint.tables,
                scope_version=template,
            )
            row.details = dict(
                row.details, source_kind="sql", source_refs=["模板 " + template[:16]]
            )
            if row.trigger_count == 1:
                issued.add(template)
                yield row.item_id
            else:
                report.deduplicated += 1


def _conversation(db, scope, payload, report, existing):
    from .conversations import collect

    filters = dict(
        uid=scope["uid"],
        pid=scope["project"].project_id,
        release_id=scope["release"],
        start=payload.start,
        end=payload.end,
    )
    rows = collect(db, **filters, limit=1000)
    seen = {ref.partition(":")[2] for ref in existing}
    if len(rows) == 1000 and len(seen) > 1000 - payload.limit:
        excluded = seen.union(r.source_ref.partition(":")[2] for r in rows)
        rows.extend(collect(db, **filters, limit=payload.limit, exclude_messages=excluded))
    accepted = 0
    for clue in rows:
        report.scanned += 1
        key = clue.source_ref.partition(":")[2]
        if key in seen:
            report.deduplicated += 1
            continue
        if accepted >= payload.limit:
            report.skipped += 1
            continue
        row = feedback.record(
            db,
            **scope,
            ref=clue.source_ref,
            question=clue.question,
            target=clue.target,
            reason=clue.reason,
            missing=clue.terms,
            scope_version=clue.kind,
        )
        refs = sorted(set(row.details.get("source_refs", []) + clue.references))[:40]
        row.details = dict(row.details, source_refs=refs, source_kind=clue.kind)
        seen.add(key)
        if row.trigger_count == 1:
            accepted += 1
            yield row.item_id
        else:
            report.deduplicated += 1


def scan(request, pid, payload, channel):
    state = request.app.state
    actor = authorized(request, pid)
    require_permission(actor, "ask:chat", project_id=pid)
    uid = actor.user.user_id
    factory = create_session_factory(state.engine)
    if channel == "coldstart":
        with factory() as db:
            project = db.get(Project, pid)
            if not project or project.project_type != "warehouse" or project.status != "active":
                raise feedback.invalid()
    view = read_release(state.engine, state.settings, pid, user_id=uid)
    report = ScanReport(
        scan_id=uuid4().hex,
        channel=channel,
        start=payload.start,
        end=payload.end,
        created_at=_utc_now(),
        release_id=view.release_id,
    )
    groups = _templates(payload, view.manifest, report) if channel == "coldstart" else None
    with factory.begin() as db:
        if db.get_bind().dialect.name == "sqlite":
            db.execute(
                update(Project).where(Project.project_id == pid).values(status=Project.status)
            )
        project = feedback.project_lock(db, pid, uid, "distill:manage", "ask:chat")
        if current_id(db, pid) != view.release_id or (
            channel == "coldstart" and project.project_type != "warehouse"
        ):
            raise feedback.invalid()
        scope = dict(
            uid=uid,
            project=project,
            channel=channel,
            release=view.release_id,
            backend=view.storage_backend,
        )
        cases = select(feedback.Feedback.item_id).where(
            feedback.Feedback.project_id == pid,
            feedback.Feedback.release_id == view.release_id,
            feedback.Feedback.channel == channel,
        )
        refs = select(feedback.Mention.source_ref).where(feedback.Mention.item_id.in_(cases))
        if groups is not None:
            refs = refs.where(
                feedback.Mention.source_ref.in_([ref for _, group in groups for ref in group])
            )
        existing = set(db.scalars(refs))
        created = list(
            _sql(db, scope, payload, groups, report, existing)
            if groups is not None
            else _conversation(db, scope, payload, report, existing)
        )
        report.queued = len(created)
        db.add(
            Scan(
                scan_id=report.scan_id,
                project_id=pid,
                user_id=uid,
                channel=channel,
                created_at=report.created_at,
                receipt=dict(report=report.model_dump(mode="json"), ids=created),
            )
        )
    return report


@router.post("/conversation/extract")
def extract(request: Request, project_id: str, payload: Window) -> ApiEnvelope[ScanReport]:
    return reply(request, scan(request, project_id, payload, "conversation"))


@router.post("/coldstart/scan")
def coldstart(request: Request, project_id: str, payload: HistoryWindow) -> ApiEnvelope[ScanReport]:
    return reply(request, scan(request, project_id, payload, "coldstart"))


@router.get("/{channel}/scans")
def scans(request: Request, project_id: str, channel: ScanChannel) -> ApiEnvelope[list[ScanReport]]:
    authorized(request, project_id)
    with create_session_factory(request.app.state.engine)() as db:
        rows = db.scalars(
            select(Scan)
            .where(Scan.project_id == project_id, Scan.channel == channel)
            .order_by(Scan.created_at.desc(), Scan.scan_id.desc())
            .limit(20)
        ).all()
        ids = {key for row in rows for key in row.receipt["ids"]}
        items = {
            r.item_id: r
            for r in db.scalars(
                select(feedback.Feedback).where(
                    feedback.Feedback.project_id == project_id,
                    feedback.Feedback.channel == channel,
                    feedback.Feedback.item_id.in_(ids),
                )
            )
        }
        reports = []
        for row in rows:
            outcome = ScanReport.model_validate(row.receipt["report"])
            for key in row.receipt["ids"]:
                item = items.get(key)
                if item and item.details.get("proposal_id"):
                    outcome.drafted += 1
                elif not item or item.status != "open":
                    outcome.failed += 1
                    outcome.failures.append(f"{key} 来源已失效或补证未完成")
            reports.append(outcome)
    return reply(request, reports)
