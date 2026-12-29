"""Authorized offline scans. Retain source receipts, never submitted SQL or result rows."""

import json
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, PrivateAttr, model_validator
from sqlalchemy import JSON, DateTime, Index, String, func, select, update
from sqlalchemy.orm import Mapped, mapped_column

from semantica_agent.core.envelope import ApiEnvelope
from semantica_agent.core.errors import AppError
from semantica_agent.core.request_context import reply
from semantica_agent.db.base import Base
from semantica_agent.db.engine import create_session_factory, database_session, read_snapshot
from semantica_agent.modules.builds.policy import baseline
from semantica_agent.modules.builds.usecases import check_scope, current_id
from semantica_agent.modules.builds.views import read_release
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.usecases import _utc_now
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.projects.pg_scope import authorize_evolution_scope
from semantica_agent.modules.warehouse.lineage_features import published_features

from . import feedback, sql_history
from .evolution_models import ColdstartSqlTemplate
from .feedback_router import authorized

ScanChannel = Literal["conversation", "coldstart"]


class ScanWindow(BaseModel):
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


class Window(ScanWindow):
    mode: Literal["summary", "interaction"] | None = None


class HistoryRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    occurred_at: AwareDatetime
    dialect: str = Field(min_length=1, max_length=64)
    sql: str = Field(min_length=1, max_length=8000, repr=False)


class HistoryWindow(ScanWindow):
    mode: Literal["mapped", "discovery"] = "mapped"
    min_frequency: int = Field(strict=True, ge=1, le=100)
    records: list[HistoryRecord] = Field(min_length=1, max_length=100, repr=False)

    @model_validator(mode="after")
    def mapped_dialects(self):
        if self.mode == "mapped" and any(
            r.dialect not in ("Presto", "Doris") for r in self.records
        ):
            raise ValueError("不支持的历史 SQL 方言")
        return self


class ScanFailure(BaseModel):
    index: int
    code: str


class ScanReport(BaseModel):
    mode: Literal["mapped", "discovery", "interaction"] | None = None
    error_buckets: dict[str, int] = Field(default_factory=dict)
    structured_failures: list[ScanFailure] = Field(default_factory=list)

    discovered: int = 0
    qualified: int = 0
    scan_id: str
    channel: ScanChannel
    start: datetime
    end: datetime
    created_at: datetime
    release_id: str
    scanned: int = 0
    deduplicated: int = 0
    registered: int = 0
    budget_blocked: int = 0
    queued: int = 0
    drafted: int = 0
    failed: int = 0
    skipped: int = 0
    failures: list[str] = Field(default_factory=list)

    _admission_errors: dict[str, str] = PrivateAttr(default_factory=dict)
    _prior_versions: dict[str, int] = PrivateAttr(default_factory=dict)

    def register(self, row, receipt):
        """Return whether this item needs live outcome tracking, even if blocked."""
        if receipt.registration_kind == "created":
            self.registered += 1
        if receipt.auto_draft_triggered:
            self.queued += 1
            return True
        if receipt.registration_kind != "created" and (
            row.status != "BUDGET_EXHAUSTED"
            or (
                row.item_id in self._prior_versions
                and row.content_version == self._prior_versions[row.item_id]
            )
        ):
            self.deduplicated += 1
            return False
        if row.status == "open":
            return True
        if row.item_id not in self._admission_errors:
            self._admission_errors[row.item_id] = row.status
            self.record_failure(row.item_id, row.status)
        return True

    def record_failure(self, item_id, status):
        self.failed += 1
        if status == "BUDGET_EXHAUSTED":
            self.budget_blocked += 1
        self.error_buckets[status] = self.error_buckets.get(status, 0) + 1
        self.failures.append(f"{item_id} 来源已失效或补证未完成（{status}）")

    def reject(self, index, code="SQL_OUT_OF_WINDOW_OR_DUPLICATE"):
        self.error_buckets[code] = self.error_buckets.get(code, 0) + 1
        self.structured_failures.append(ScanFailure(index=index, code=code))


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
                raise AppError.invalid(
                    "SCAN_INVALID", "请检查授权、时间窗、数量和输入格式"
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
            report.reject(index)
            report.skipped += 1
            continue
        report.scanned += 1
        key = "sql:" + feedback.digest(item.source_id)[:48]
        if key in seen:
            report.reject(index)
            report.deduplicated += 1
            continue
        try:
            hint = sql_history.extract(item.sql, item.dialect, manifest, mode=payload.mode)
            feedback.checked(hint.summary, 400)
            for term in hint.terms:
                feedback.checked(term, 120)
            for table in hint.tables:
                feedback.checked(table, 160)
        except (AppError, ValueError) as exc:
            report.reject(
                index,
                exc.code
                if isinstance(exc, sql_history.PatternError)
                else "SQL_SENSITIVE_OR_REDACTED",
            )
            report.failed += 1
            report.failures.append(f"第 {index} 条未通过只读语法或映射校验")
            continue
        seen.add(key)
        groups[hint.template_hash][key] = (index, hint)
    return sorted(groups.items(), key=lambda pair: (-len(pair[1]), pair[0]))


def _sql(db, scope, payload, groups, report, existing, origin):
    issued = set()
    for template, records in groups:
        fresh = {}
        for ref, (index, hint) in records.items():
            if ref in existing:
                report.reject(index)
            else:
                fresh[ref] = hint
        report.deduplicated += len(records) - len(fresh)
        records = fresh
        if len(records) < payload.min_frequency:
            report.skipped += len(records)
            continue
        for ref, hint in records.items():
            if len(issued) >= payload.limit and template not in issued:
                report.skipped += 1
                continue
            row, receipt = feedback.register(
                db,
                **scope,
                ref=ref,
                question=hint.summary,
                reason="历史模板只提供线索，常量已移除，业务条件需独立证据。",
                missing=hint.terms,
                tables=hint.tables,
                scope_version=template,
            )
            refs = set(row.details.get("source_refs", []))
            refs.add("模板 " + template[:16])
            if origin:
                refs.add("授权报表" if origin == "report" else "DTB 审计")
            row.details = dict(
                row.details,
                source_kind="sql",
                source_refs=sorted(refs),
                requires_manual_review=True,
            )
            if receipt.registration_kind == "created":
                issued.add(template)
            if report.register(row, receipt):
                yield row.item_id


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
        row, receipt = feedback.register(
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
        if receipt.registration_kind == "created":
            accepted += 1
        if report.register(row, receipt):
            yield row.item_id


def scan(request, pid, payload, channel):
    state = request.app.state
    actor = authorized(request, pid)
    require_permission(actor, "ask:chat", project_id=pid)
    uid = actor.user.user_id
    return run_scan(state.engine, state.settings, pid, uid, payload, channel)


def run_scan(engine, settings, pid, uid, payload, channel, *, origin=None):
    factory = create_session_factory(engine)
    if channel == "coldstart":
        with factory() as db:
            project = db.get(Project, pid)
            if not project or project.project_type != "warehouse" or project.status != "active":
                raise feedback.invalid()
    view = read_release(engine, settings, pid, user_id=uid)
    report = ScanReport(
        scan_id=uuid4().hex,
        channel=channel,
        mode=None if payload.mode == "summary" else payload.mode,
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
        report._prior_versions = {
            item_id: version
            for item_id, version in db.execute(
                select(feedback.Feedback.item_id, feedback.Feedback.content_version).where(
                    feedback.Feedback.project_id == pid,
                    feedback.Feedback.release_id == view.release_id,
                    feedback.Feedback.channel == channel,
                )
            ).all()
        }
        refs = select(feedback.Mention.source_ref).where(feedback.Mention.item_id.in_(cases))
        if groups is not None:
            refs = refs.where(
                feedback.Mention.source_ref.in_([ref for _, group in groups for ref in group])
            )
        if report.mode == "interaction":
            from .conversations import enqueue_interactions

            origin = "interaction"
            created = enqueue_interactions(db, scope, payload, report, cases)
        elif report.mode == "discovery":
            check_scope(db, settings, pid, view.manifest)
            _discover(db, pid, uid, view.manifest["b_version"], groups, payload, report)
            created = []
        else:
            existing = set(db.scalars(refs))
            created = list(
                _sql(db, scope, payload, groups, report, existing, origin)
                if groups is not None
                else _conversation(db, scope, payload, report, existing)
            )
        db.add(
            Scan(
                scan_id=report.scan_id,
                project_id=pid,
                user_id=uid,
                channel=channel,
                created_at=report.created_at,
                receipt=dict(
                    report=report.model_dump(mode="json"),
                    ids=list(dict.fromkeys(created)),
                    admission_errors=report._admission_errors,
                    origin=origin,
                ),
            )
        )
    return report


def _discover(db, pid, uid, batch, groups, payload, report):
    # The caller holds the project lock, including for a first insert. The database
    # uniqueness constraint alone only protects a single B delivery.
    if not batch:
        raise feedback.invalid()
    authorize_evolution_scope(db, project_id=pid, actor_user_id=uid, action="write")
    model = ColdstartSqlTemplate
    existing = {
        r.pattern_hash: r
        for r in db.scalars(
            select(model).where(
                model.project_id == pid, model.pattern_hash.in_([key for key, _ in groups])
            )
        )
    }
    for pos, (key, records) in enumerate(groups):
        if pos >= payload.limit:
            report.skipped += len(records)
            continue
        row = existing.get(key)
        sources = set(json.loads(row.source_hashes_json)) if row else set()
        for source, (index, _) in records.items():
            if source in sources:
                report.deduplicated += 1
                report.reject(index)
            sources.add(source)
        if not row:
            report.discovered += 1
            _, hint = next(iter(records.values()))
            row = model(
                template_id=uuid4().hex,
                project_id=pid,
                pattern_hash=key,
                normalized_template=hint.summary,
                created_at=report.created_at,
                tables_json=json.dumps(hint.tables),
                columns_json=json.dumps(hint.columns),
                joins_json=json.dumps(hint.joins),
                filters_json=json.dumps(hint.filters),
                aggregations_json=json.dumps(hint.aggregations),
            )
            db.add(row)
        # Count low-frequency evidence across scans. Only count a qualification
        # once, when the current threshold is crossed by a new distinct source.
        if (row.distinct_source_count or 0) < payload.min_frequency <= len(sources):
            report.qualified += 1
        if row.b_batch_id != batch or row.distinct_source_count != len(sources):
            row.b_batch_id = batch
            row.source_hashes_json = json.dumps(sorted(sources))
            row.distinct_source_count = len(sources)
            row.updated_at = report.created_at


class TemplateItem(BaseModel):
    template_id: str
    template_hash: str
    b_batch_id: str
    normalized_template: str
    tables: list[str]
    columns: list[str]
    joins: list[list[str]]
    filters: list[list[str]]
    aggregations: list[list[str]]
    distinct_source_count: int
    frequency: int
    status: str
    anti_double_agg_warnings: list[str] = Field(default_factory=list)
    b3_evidence_unavailable: bool = False
    pre_aggregated_metrics: dict[str, list[str]] = Field(default_factory=dict)


class TemplatePage(BaseModel):
    items: list[TemplateItem]
    page: int
    page_size: int
    total: int
    total_pages: int


@router.get("/coldstart/templates")
def templates(
    request: Request,
    project_id: str,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=100),
    min_frequency: int = Query(1, ge=1),
) -> ApiEnvelope[TemplatePage]:
    model = ColdstartSqlTemplate
    with read_snapshot(request.app.state.engine) as db:
        actor = authorized(request, project_id)
        authorize_evolution_scope(
            db, project_id=project_id, actor_user_id=actor.user.user_id, action="read"
        )
        version = current_id(db, project_id)
        if not version:
            return reply(
                request,
                TemplatePage(items=[], page=page, page_size=page_size, total=0, total_pages=0),
            )
        view = baseline(db, project_id, version)
        check_scope(db, request.app.state.settings, project_id, view)
        criteria = (
            model.project_id == project_id,
            model.b_batch_id == view["b_version"],
            model.distinct_source_count >= min_frequency,
        )
        total = db.scalar(select(func.count()).select_from(model).where(*criteria))
        rows = db.scalars(
            select(model)
            .where(*criteria)
            .order_by(model.distinct_source_count.desc(), model.pattern_hash)
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        items = [
            TemplateItem(
                template_id=r.template_id,
                template_hash=r.pattern_hash,
                b_batch_id=r.b_batch_id,
                normalized_template=r.normalized_template,
                tables=json.loads(r.tables_json),
                columns=json.loads(r.columns_json),
                joins=json.loads(r.joins_json),
                filters=json.loads(r.filters_json),
                aggregations=json.loads(r.aggregations_json),
                distinct_source_count=r.distinct_source_count,
                frequency=r.distinct_source_count,
                status=r.status,
            )
            for r in rows
        ]
        names = {name for item in items for name in item.tables}
        bundles = published_features(db, view, names)
        for item in items:
            for name in item.tables:
                if name not in bundles:
                    item.b3_evidence_unavailable = True
                    continue
                feature, _ = bundles[name]
                item.b3_evidence_unavailable |= feature.incomplete
                if feature.is_pre_aggregated:
                    item.pre_aggregated_metrics[name] = feature.pre_aggregated_metrics
                    item.anti_double_agg_warnings.extend(
                        f"{name} · {warning}" for warning in feature.anti_double_agg_warnings
                    )
    return reply(
        request,
        TemplatePage(
            items=items,
            total=total,
            page=page,
            page_size=page_size,
            total_pages=(total + page_size - 1) // page_size,
        ),
    )


@router.post("/conversation/extract")
def extract(request: Request, project_id: str, payload: Window) -> ApiEnvelope[ScanReport]:
    return reply(request, scan(request, project_id, payload, "conversation"))


@router.post("/coldstart/scan")
def coldstart(request: Request, project_id: str, payload: HistoryWindow) -> ApiEnvelope[ScanReport]:
    return reply(request, scan(request, project_id, payload, "coldstart"))


@router.get("/{channel}/scans")
def scans(request: Request, project_id: str, channel: ScanChannel) -> ApiEnvelope[list[ScanReport]]:
    authorized(request, project_id)
    with database_session(request.app.state.engine) as db:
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
            # Admission errors are appended after input validation. Preserve input
            # failures and the original queue count while replacing live outcomes.
            admission = row.receipt.get("admission_errors", {})
            if admission:
                outcome.failed -= len(admission)
                outcome.budget_blocked = 0
                del outcome.failures[-len(admission) :]
                for status in admission.values():
                    outcome.error_buckets[status] -= 1
                    if not outcome.error_buckets[status]:
                        del outcome.error_buckets[status]
            for key in row.receipt["ids"]:
                item = items.get(key)
                if item and item.details.get("proposal_id"):
                    outcome.drafted += 1
                elif not item or item.status != "open":
                    outcome.record_failure(key, item.status if item else "SOURCE_UNAVAILABLE")
            reports.append(outcome)
    return reply(request, reports)
