"""Private, time-limited turn bodies. Never pass these bodies to public telemetry."""

import json
import re
from datetime import datetime, timedelta
from hashlib import sha256
from typing import Literal
from uuid import uuid4

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import (
    JSON,
    DateTime,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
    cast,
    delete,
    func,
    select,
    text,
    true,
)
from sqlalchemy.orm import Mapped, aliased, mapped_column
from sqlglot.errors import SqlglotError

from semantica_agent.core.envelope import as_utc, utc_now
from semantica_agent.core.errors import AppError
from semantica_agent.db.base import Base
from semantica_agent.db.engine import lock_write_scope
from semantica_agent.modules.documents.parser import ParsedLine, scan_sensitive_content
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.usecases import _record_audit, resolve_job_actor
from semantica_agent.modules.projects.pg_scope import evolution_read_scope
from semantica_agent.modules.workspace.models import McpServiceAccount


class SqlAttempt(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sql: str = Field(min_length=1, max_length=100000)
    status: Literal[
        "draft", "validation_failed", "validated", "confirmed", "executed", "execution_failed"
    ]


class ExternalTrace(BaseModel):
    model_config = ConfigDict(extra="forbid")
    client_turn_id: str = Field(pattern=r"^[a-zA-Z0-9_.-]{1,96}$")
    version: int = Field(ge=1, le=2147483647, strict=True)
    question: str | None = Field(default=None, max_length=32768)
    answer: str | None = Field(default=None, max_length=131072)
    sql_attempts: list[SqlAttempt] | None = Field(default=None, max_length=50)
    completed_at: AwareDatetime
    complete: bool = Field(strict=True)
    consent: Literal[True]


RETENTION = timedelta(days=30)


class InteractionTrace(Base):
    __tablename__ = "interaction_traces"
    __table_args__ = (
        UniqueConstraint("sa_id", "turn_id", "version", name="uq_trace_upload"),
        Index("ix_trace_project", "project_id", "completed_at", "trace_id"),
        Index("ix_trace_expiry", "expires_at"),
    )

    trace_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    project_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("projects.project_id", ondelete="CASCADE")
    )
    user_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("iam_users.user_id", ondelete="CASCADE")
    )
    source: Mapped[str] = mapped_column(String(16))
    session_id: Mapped[str] = mapped_column(String(64))
    turn_id: Mapped[str] = mapped_column(String(96))
    version: Mapped[int]
    release_id: Mapped[str | None] = mapped_column(String(32))
    run_id: Mapped[str | None] = mapped_column(
        ForeignKey("chat_runs.run_id", ondelete="CASCADE"), unique=True
    )
    sa_id: Mapped[str | None] = mapped_column(String(64))
    fingerprint: Mapped[str | None] = mapped_column(String(64))
    question: Mapped[str | None] = mapped_column(Text)
    answer: Mapped[str | None] = mapped_column(Text)
    sql_attempts: Mapped[list | None] = mapped_column(JSON)
    references_json: Mapped[list] = mapped_column(JSON)
    complete: Mapped[bool]
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


def _body(value):
    # Never ingest file contents, credential-bearing text or tabular previews.
    if not value or not value.strip():
        return None
    if (
        "\x00" in value
        or re.search(
            r"(?i)sda_sa_|bearer\s+|(?:sk|ghp)[_-][a-z0-9_-]{6,}|"
            r"(?:secret|token|password|passwd|(?:api|dev|access|private|pull)[_ -]?key|"
            r"cookie|密码|密钥)[\"']?\s*[:=]",
            value,
        )
        or re.search(
            r"(?m)^\s*\|.+\||^.*\t.*\n.*\t|[\"'](?:rows|preview|result_manifest)[\"']\s*:", value
        )
        or scan_sensitive_content([ParsedLine(1, value, "trace")])
    ):
        return None
    return value


def bind_trace_scope(db, project_id, user_id=None, *, mode="owner"):
    """Bind a previously authorized project. Keep chat writes scoped to one owner."""
    if db.get_bind().dialect.name != "postgresql":
        return
    from semantica_agent.modules.projects.pg_scope import _bind_project

    _bind_project(db, project_id)
    scope = "owner:" + user_id if mode == "owner" else mode
    if not db.scalar(
        text("""
        SELECT set_config('semantica.trace_scope', :scope, true)
        WHERE row_security_active('public.interaction_traces'::regclass)
            AND current_user = 'semantica_runtime'
    """),
        {"scope": scope},
    ):
        raise AppError.unavailable("TRACE_SCOPE_UNAVAILABLE", "交互记录隔离不可用")


def purge_expired_traces(db, project_id):
    bind_trace_scope(db, project_id, mode="purge")
    if db.get_bind().dialect.name == "postgresql":
        # No WHERE clause: PostgreSQL enforces the FOR DELETE RLS policy directly
        # (project_id = current_setting and expires_at <= statement_timestamp and purge scope)
        # without requiring FOR SELECT visibility on expired rows.
        statement = delete(InteractionTrace).execution_options(synchronize_session=False)
    else:
        statement = delete(InteractionTrace).where(
            InteractionTrace.project_id == project_id, InteractionTrace.expires_at <= utc_now()
        )
    from .conversations import scrub_legacy_interactions

    deleted = db.execute(statement).rowcount
    scrub_legacy_interactions(db, project_id)
    return deleted


def start_web_trace(db, run, trace_id):
    if run.is_evaluation:
        return
    purge_expired_traces(db, run.project_id)
    bind_trace_scope(db, run.project_id, run.user_id)
    db.flush()
    db.add(
        InteractionTrace(
            trace_id=trace_id or uuid4().hex,
            source="web",
            user_id=run.user_id,
            session_id=run.session_id,
            run_id=run.run_id,
            turn_id=run.message_id,
            project_id=run.project_id,
            release_id=run.release_id,
            version=1,
            question=_body(run.content),
            complete=False,
            references_json=[],
            expires_at=utc_now() + RETENTION,
        )
    )


def _web_trace(db, project_id, user_id, session_id, turn_id, release_id):
    bind_trace_scope(db, project_id, user_id)
    return db.scalar(
        select(InteractionTrace)
        .filter_by(
            project_id=project_id,
            user_id=user_id,
            session_id=session_id,
            turn_id=turn_id,
            release_id=release_id,
            source="web",
        )
        .where(InteractionTrace.expires_at > utc_now())
        .with_for_update()
    )


def finish_web_trace(db, run):
    from semantica_agent.modules.chat.models import ChatEvent

    if run.is_evaluation:
        return
    trace = _web_trace(
        db, run.project_id, run.user_id, run.session_id, run.message_id, run.release_id
    )
    if not trace:
        return
    parts = []
    refs = set()
    for event, payload in db.execute(
        select(ChatEvent.event, ChatEvent.payload)
        .where(
            ChatEvent.run_id == run.run_id, ChatEvent.event.in_(("message.delta", "tool.result"))
        )
        .order_by(ChatEvent.seq)
    ):
        if event == "message.delta":
            parts.append(payload["delta"])
        else:
            refs.update(c["ref"] for c in payload.get("citations", []) if c.get("ref"))
    trace.references_json = sorted(refs)
    trace.answer = _body("".join(parts))
    trace.completed_at = utc_now()
    if run.status == "completed":
        trace.sql_attempts = trace.sql_attempts or []
        trace.complete = bool(
            trace.question and trace.answer and all(a["sql"] for a in trace.sql_attempts)
        )


def record_web_sql(db, plan, sql, status, *, replace_draft=False):
    trace = _web_trace(
        db, plan.project_id, plan.user_id, plan.chat_session, plan.message_id, plan.release_id
    )
    if not trace:
        return
    attempts = trace.sql_attempts or []
    if replace_draft and attempts and attempts[-1]["status"] == "draft":
        attempts = attempts[:-1]
    attempt = dict(
        sql=_body(sql),
        attempt_seq=len(attempts) + 1,
        status=status,
        verified_status=status,
        version=(plan.validation or {}).get("version"),
    )
    trace.sql_attempts = [*attempts, attempt]
    if not attempt["sql"]:
        trace.complete = False


def _execution_status(status):
    return {"completed": "executed", "failed": "execution_failed", "unknown": "unknown"}.get(
        status, "confirmed"
    )


def record_web_execution(db, plan, execution):
    if (
        not plan.chat_session
        or execution.user_id != plan.user_id
        or execution.project_id != plan.project_id
        or execution.release_id != plan.release_id
    ):
        return
    trace = _web_trace(
        db, plan.project_id, plan.user_id, plan.chat_session, plan.message_id, plan.release_id
    )
    if not trace:
        return
    status = _execution_status(execution.status)
    trace.sql_attempts = [
        dict(attempt, status=status, verified_status=status, query_exec_id=execution.query_exec_id)
        if attempt.get("version") == execution.version
        else attempt
        for attempt in trace.sql_attempts or []
    ]


def _sql_key(sql, dialect):
    from semantica_agent.modules.query.syntax import parse_readonly

    try:
        return parse_readonly(sql, dialect).sql(dialect=dialect.lower())
    except (SqlglotError, ValueError, RecursionError, OverflowError):
        return None


def _ordered_matches(attempts, evidence):
    # Keep only pairs shared by every longest in-order alignment. In particular,
    # one occurrence on either side cannot disambiguate two identical retries.
    # Unsubmitted client drafts cannot claim server validation/execution evidence.
    keys = {}
    previous = [(0, frozenset())] * (len(attempts) + 1)
    for j, (validation, _) in enumerate(evidence):
        dialect = validation.get("dialect", "").lower()
        if dialect not in keys:
            keys[dialect] = [
                None if a.status == "draft" else _sql_key(a.sql, dialect) for a in attempts
            ]
        key = _sql_key(validation["sql"], dialect)
        current = [previous[0]]
        for i, client_key in enumerate(keys[dialect]):
            options = [previous[i + 1], current[i]]
            if key and key == client_key:
                length, pairs = previous[i]
                options.append((length + 1, pairs | {(i, j)}))
            best = max(length for length, _ in options)
            common = frozenset.intersection(*(p for n, p in options if n == best))
            current.append((best, common))
        previous = current
    return {i: evidence[j][1] for i, j in previous[-1][1]}


def _other_turn_claims(db, ctx, turn_id, field):
    # Project only execution/version IDs, never other turns' SQL bodies. The account
    # row lock in submit_external_trace serializes competing claims across turns.
    t = InteractionTrace
    if db.get_bind().dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import JSONB, JSONPATH

        values = func.jsonb_path_query(cast(t.sql_attempts, JSONB), cast("$[*]", JSONPATH))
        entries = values.table_valued("value").render_derived()
        key = func.jsonb_extract_path_text(entries.c.value, field)
    else:
        entries = func.json_each(t.sql_attempts).table_valued("value")
        key = func.json_extract(entries.c.value, f"$.{field}")
    return (
        select(key)
        .select_from(t)
        .join(entries, true())
        .where(
            t.project_id == ctx.project_id,
            t.sa_id == ctx.sa_id,
            t.turn_id != turn_id,
            key.is_not(None),
        )
    )


def _validation_in_time(validation, completed_at):
    try:
        for name in ("created_at", "updated_at", "validated_at"):
            stamp = validation.get(name)
            if stamp is None:
                continue
            if isinstance(stamp, str):
                stamp = as_utc(datetime.fromisoformat(stamp)).timestamp()
            if stamp > completed_at.timestamp():
                return False
        # query.plans stores only an integer expiry, 15 minutes from validation.
        expiry = validation.get("expires_at")
        return expiry is None or expiry <= completed_at.timestamp() + 15 * 60
    except (TypeError, ValueError, OverflowError):
        return False


def _client_attempts(db, ctx, attempts, completed_at, turn_id):
    from semantica_agent.modules.query.execution import Execution
    from semantica_agent.modules.query.plans import QueryPlan

    if not attempts:
        return attempts
    plan = db.scalar(
        select(QueryPlan).filter_by(
            mcp_session=ctx.session_hash,
            project_id=ctx.project_id,
            user_id=ctx.user_id,
            release_id=ctx.release_id,
        )
    )
    evidence = []
    if plan:
        executions = select(Execution).filter_by(
            slot=plan.slot,
            project_id=ctx.project_id,
            user_id=ctx.user_id,
            release_id=ctx.release_id,
        )
        for validation, key, status in db.execute(
            executions.with_only_columns(
                Execution.validation, Execution.query_exec_id, Execution.status
            )
            .where(
                Execution.created_at <= as_utc(completed_at),
                Execution.query_exec_id.not_in(
                    _other_turn_claims(db, ctx, turn_id, "query_exec_id")
                ),
                Execution.version.not_in(_other_turn_claims(db, ctx, turn_id, "version")),
            )
            .order_by(Execution.created_at, Execution.query_exec_id)
        ):
            verified = dict(
                verified_status=_execution_status(status),
                version=validation["version"],
                query_exec_id=key,
            )
            evidence.append((validation, verified))
        # An excluded execution or another turn's validation must not reappear here.
        if (
            plan.validation
            and _validation_in_time(plan.validation, completed_at)
            and not db.scalar(
                select(executions.where(Execution.version == plan.validation["version"]).exists())
            )
            and plan.validation["version"]
            not in set(db.scalars(_other_turn_claims(db, ctx, turn_id, "version")))
        ):
            verified = dict(verified_status="validated", version=plan.validation["version"])
            evidence.append((plan.validation, verified))
    matches = _ordered_matches(attempts, evidence)
    return [
        dict(
            attempt_seq=i + 1,
            sql=_body(item.sql),
            status=item.status,
            **matches.get(i, {"verified_status": None}),
        )
        for i, item in enumerate(attempts)
    ]


def submit_external_trace(db, ctx, arguments: dict, *, trace_id=None) -> dict:
    """The caller authenticates the MCP session. Recheck delegation at the write boundary."""
    now = utc_now()
    account = db.scalar(
        select(McpServiceAccount)
        .filter_by(
            sa_id=ctx.sa_id,
            project_id=ctx.project_id,
            owner_user_id=ctx.user_id,
            allow_interaction_upload=True,
            revoked_at=None,
        )
        .where(McpServiceAccount.expires_at > now)
        .with_for_update()
    )
    if not account or not ctx.initialized or arguments.get("consent") is not True:
        raise AppError.forbidden("TRACE_CONSENT_REQUIRED", "需要单独授权并明确确认本轮回传")
    try:
        item = ExternalTrace.model_validate(arguments)
    except ValidationError:
        raise AppError.invalid("INVALID_TRACE", "请核对轮次、正文、SQL 和完成时间") from None
    if not _body(item.client_turn_id):
        raise AppError.invalid("INVALID_TRACE", "请核对轮次编号")
    fingerprint = sha256(
        json.dumps(item.model_dump(mode="json"), sort_keys=True).encode()
    ).hexdigest()
    lock_write_scope(db, "trace", ctx.sa_id + ":" + item.client_turn_id)
    purge_expired_traces(db, ctx.project_id)
    bind_trace_scope(db, ctx.project_id, ctx.user_id)
    t = InteractionTrace
    # Prefer an exact replay even when a later version already exists.
    row = db.execute(
        select(t.trace_id, t.fingerprint, t.version, t.complete)
        .filter_by(
            project_id=ctx.project_id,
            user_id=ctx.user_id,
            sa_id=ctx.sa_id,
            turn_id=item.client_turn_id,
        )
        .where(t.version >= item.version)
        .order_by(t.version)
        .limit(1)
    ).first()
    if row:
        if row.version != item.version or row.fingerprint != fingerprint:
            raise AppError.conflict("TRACE_VERSION_CONFLICT", "本轮内容已变化，请提高版本号")
        return dict(trace_id=row.trace_id, duplicate=True, complete=row.complete)
    question, answer = _body(item.question), _body(item.answer)
    sql = _client_attempts(db, ctx, item.sql_attempts, item.completed_at, item.client_turn_id)
    complete = bool(
        item.complete and question and answer and sql is not None and all(a["sql"] for a in sql)
    )
    refs = sorted(
        k for k, v in ctx.evidence.items() if isinstance(v, dict) and v.get("zone") in {"B", "C"}
    )
    row = InteractionTrace(
        trace_id=trace_id or uuid4().hex,
        source="external",
        project_id=ctx.project_id,
        user_id=ctx.user_id,
        session_id=ctx.session_hash,
        sa_id=ctx.sa_id,
        release_id=ctx.searched_release,
        turn_id=item.client_turn_id,
        version=item.version,
        fingerprint=fingerprint,
        question=question,
        answer=answer,
        sql_attempts=sql,
        references_json=refs,
        complete=complete,
        completed_at=as_utc(item.completed_at),
        expires_at=now + RETENTION,
    )
    db.add(row)
    db.flush()
    return dict(trace_id=row.trace_id, duplicate=False, complete=row.complete)


def _live_trace_query(project_id, release_id, *columns):
    t = InteractionTrace
    newer = aliased(t)
    return select(*columns).where(
        t.project_id == project_id,
        t.release_id == release_id,
        t.complete.is_(True),
        t.expires_at > utc_now(),
        ~select(newer.trace_id)
        .where(
            newer.project_id == project_id,
            newer.sa_id == t.sa_id,
            newer.turn_id == t.turn_id,
            newer.version > t.version,
        )
        .exists(),
    )


def trace_is_live(db, project_id, release_id, trace_id):
    bind_trace_scope(db, project_id, mode="review")
    t = InteractionTrace
    query = _live_trace_query(
        project_id, release_id, t.trace_id, t.version, t.complete, t.expires_at, t.release_id
    )
    return db.execute(query.where(t.trace_id == trace_id)).first() is not None


def interaction_batch(db, project_id, release_id, *, start, end, exclude_ids, limit):
    """Count the whole window and page only unseen metadata in one snapshot."""
    bind_trace_scope(db, project_id, mode="review")
    t = InteractionTrace
    eligible = (
        _live_trace_query(
            project_id,
            release_id,
            t.trace_id,
            t.source,
            t.completed_at,
            t.trace_id.in_(exclude_ids).label("registered"),
        )
        .where(t.completed_at >= start, t.completed_at < end)
        .cte()
    )
    e = eligible.c
    totals = (
        select(func.count().label("total"), func.count().filter(e.registered).label("registered"))
        .select_from(eligible)
        .subquery()
    )
    fresh = (
        select(e.trace_id, e.source, e.completed_at)
        .where(~e.registered)
        .order_by(e.completed_at.desc(), e.trace_id.desc())
        .limit(limit)
        .subquery()
    )
    rows = db.execute(
        select(totals, fresh)
        .select_from(totals.outerjoin(fresh, true()))
        .order_by(fresh.c.completed_at.desc(), fresh.c.trace_id.desc())
    ).all()
    return rows[0].total, rows[0].registered, [row for row in rows if row.trace_id is not None]


def conversation_traces(
    db, project_id, release_id, *, limit=100, start=None, end=None, trace_id=None, exclude_ids=None
):
    """Return registration metadata only, even when a body is already in the identity map."""
    bind_trace_scope(db, project_id, mode="review")
    t = InteractionTrace
    query = _live_trace_query(project_id, release_id, t.trace_id, t.source, t.completed_at)
    if start is not None:
        query = query.where(t.completed_at >= start)
    if end is not None:
        query = query.where(t.completed_at < end)
    if trace_id is not None:
        query = query.where(t.trace_id == trace_id)
    if exclude_ids is not None:
        query = query.where(t.trace_id.not_in(exclude_ids))
    return db.execute(query.order_by(t.completed_at.desc(), t.trace_id.desc()).limit(limit)).all()


def read_trace_body(db, project_id, trace_id, *, uid, request_id, investigation_release=None):
    """Caller commits the audit before handing private text to a reviewer or model."""
    from semantica_agent.modules.builds.usecases import current_id

    t = InteractionTrace
    with evolution_read_scope(
        db, project_id=project_id, actor_user_id=uid, permission="distill:manage"
    ):
        if investigation_release is not None:
            actor = resolve_job_actor(db, user_id=uid, job_id=request_id, project_id=project_id)
            for permission in ("ask:chat", "distill:manage"):
                require_permission(actor, permission, project_id=project_id)
            if current_id(db, project_id) != investigation_release:
                raise AppError.conflict("RELEASE_CHANGED", "生效版本已变更")
            query = _live_trace_query(project_id, investigation_release, t)
        else:
            # Reviewers can inspect incomplete and superseded turns within retention.
            query = select(t).where(t.project_id == project_id, t.expires_at > utc_now())
        bind_trace_scope(db, project_id, mode="review")
        query = query.where(t.trace_id == trace_id).execution_options(populate_existing=True)
        row = db.scalar(query)
        if not row:
            raise AppError.not_found("TRACE_NOT_FOUND", "未找到记录或记录已到期")
    _record_audit(
        db,
        action="interaction_trace_read",
        outcome="succeeded",
        request_id=request_id,
        now=utc_now(),
        actor_user_id=uid,
        project_id=project_id,
        target_id=trace_id,
    )
    return row
