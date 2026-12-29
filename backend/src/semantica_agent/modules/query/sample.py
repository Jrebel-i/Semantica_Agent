"""Explicit personal sampling. Never publish business rows or use the project pull key."""

import math
import re
import time
from contextlib import ExitStack, contextmanager
from datetime import date, datetime

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from semantica_agent.core.errors import AppError
from semantica_agent.core.request_context import current_request_id
from semantica_agent.modules.builds.policy import digest
from semantica_agent.modules.builds.usecases import current_id
from semantica_agent.modules.builds.views import read_release
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.usecases import _record_audit, _utc_now
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.warehouse.gateway import DtbGatewayError

from .live_schema import resolve_live_schema
from .mapping import Mapping
from .validation import validate


class SampleOptions(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    columns: list[str] | None = Field(default=None, min_length=1, max_length=15)
    limit: int = Field(default=5, ge=1, le=20)


class SampleInput(SampleOptions):
    batch_id: str = Field(min_length=1, max_length=64)


class SampleResult(BaseModel):
    table_fqn: str
    batch_id: str
    release_id: str
    columns: list[str]
    rows: list[list[str | None]]
    partitions: dict[str, str]
    sampled_at: datetime


def _denied():
    return AppError.forbidden("SAMPLE_DENIED", "表或字段不在当前取样范围内")


def _columns(view, table, options, *, live_schema=None):
    mapping = Mapping(view, live_schema=live_schema)
    schema = mapping.schema.get_table(table)
    if not schema or schema.partition_error or not mapping.datasets[table]:
        raise _denied()
    allowed = [
        field["name"] for field in schema.columns if mapping.mapped_fields((table, field["name"]))
    ]
    selected = options.columns if options.columns is not None else allowed[:15]
    partitions = schema.partition_columns
    if (
        not selected
        or len(set(selected)) != len(selected)
        or not set([*selected, *partitions]) <= set(allowed)
        or any(
            not re.fullmatch("[a-zA-Z_][a-zA-Z0-9_]*", key)
            for key in [*table.split("."), *selected, *partitions]
        )
    ):
        raise _denied()
    return selected, {key: schema.column_types[key] for key in partitions}


def _literal(data_type: str, value: str) -> str:
    kind = data_type.upper().strip()
    if not re.fullmatch(r"[0-9]+|[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise ValueError
    if re.fullmatch(r"STRING|(?:VAR)?CHAR(?:\([0-9]+\))?", kind):
        return f"'{value}'"
    if kind == "DATE" and date.fromisoformat(value).isoformat() == value:
        return f"DATE '{value}'"
    bits = {"TINYINT": 8, "SMALLINT": 16, "INT": 32, "INTEGER": 32, "BIGINT": 64}.get(kind)
    if bits and str(int(value)) == value and int(value) < 2 ** (bits - 1):
        return value
    raise ValueError


def _cell(value):
    if value is None:
        return None
    if (
        type(value) not in (str, int, float, bool)
        or isinstance(value, float)
        and not math.isfinite(value)
    ):
        raise ValueError
    if len(str(value)) > 16384:
        raise ValueError
    return str(value)


def sample(state, pid, uid, table, options, request_id, authorize_actor, context=None):
    from semantica_agent.modules.mcp.models import TurnSession

    from .execution import personal
    from .sample_gateway import latest_partition_sql, resolve_latest, run_query

    engine = state.engine
    settings = state.settings
    deadline = time.monotonic() + min(settings.dtb_pull_deadline_seconds, 60)

    web = isinstance(context, TurnSession)
    actor_key = context.run_id if web else context.sa_id if context else None
    target = digest(f"{pid}:{table}")

    release = None

    def audit(stage, outcome):
        with Session(engine) as db, db.begin():
            _record_audit(
                db,
                action="sample_" + stage,
                actor_user_id=uid,
                session_id=actor_key,
                outcome=outcome,
                request_id=current_request_id.get() or request_id,
                now=_utc_now(),
                reason_code=target,
                category="query",
                project_id=pid,
                target_id=target,
                release_id=release.release_id if release else None,
            )

    def access():
        actor = authorize_actor()
        if context:
            if actor.owner_user_id != uid or (actor.run_id if web else actor.sa_id) != actor_key:
                raise _denied()
        else:
            if actor.user.user_id != uid:
                raise _denied()
            for permission in ("knowledge:assets", "ask:chat"):
                require_permission(actor, permission, project_id=pid)

    try:
        access()
        with Session(engine) as db:
            project = db.get(Project, pid)
            if project and project.project_type != "warehouse":
                raise AppError.invalid("PROJECT_NO_WAREHOUSE_ZONE", "纯知识项目不支持物理取样")
        release = read_release(
            engine, settings, pid, user_id=uid, release_id=context.release_id if context else None
        )
        if context:
            from semantica_agent.modules.mcp.evidence import bind

            bind(context, release)
        view = release.manifest

        def schema_for(db):
            return resolve_live_schema(
                db, settings, pid, [table], expected_scope_hash=view.get("scope_hash")
            )

        with Session(engine) as db:
            live_schema = schema_for(db)
        batch = live_schema.batch_id
        if not context and options.batch_id != batch:
            raise AppError.conflict("SAMPLE_VERSION_CHANGED", "请切换到最新交付的表版本")
        columns, types = _columns(view, table, options, live_schema=live_schema)
        keys = list(types)
        dialect = view["policy"]["dialect"]
        if dialect not in ("Doris", "Presto"):
            raise ValueError
        fingerprint = None

        def _check_live(db, *, lock=False):
            if context:
                active = db.get(type(context), context.session_hash, with_for_update=lock)
                if not active or active.revision != context.revision:
                    raise _denied()
            project = db.get(Project, pid, with_for_update=lock)
            if (
                not project
                or project.status != "active"
                or project.project_type != "warehouse"
                or current_id(db, pid) != release.release_id
            ):
                raise _denied()
            current = schema_for(db)
            if current.batch_id != batch or current.schema_digest != live_schema.schema_digest:
                raise _denied()
            return current

        def authorize(stage):
            nonlocal fingerprint
            access()
            with Session(engine) as db:
                current = _check_live(db)
            if stage != "poll":
                live = read_release(engine, settings, pid, user_id=uid)
                if (
                    live.release_id != release.release_id
                    or live.manifest_digest != release.manifest_digest
                    or _columns(live.manifest, table, options, live_schema=current)
                    != (columns, types)
                ):
                    raise _denied()
            secret, marker = personal(engine, settings, uid)
            if fingerprint is not None and marker != fingerprint:
                raise _denied()
            fingerprint = marker
            if stage != "return":
                audit(stage, "authorized")
            return secret

        @contextmanager
        def submit_boundary():
            secret = authorize("submit")
            # Hold the project lock across the final live-schema recheck until dispatch.
            with ExitStack() as boundary:
                db = boundary.enter_context(Session(engine))
                _check_live(db, lock=True)
                yield secret, boundary.close

        gateway = state.dtb_gateway_client
        partitions = {}
        if keys:
            metadata = latest_partition_sql(
                table, keys, catalog_by_type=settings.dtb_gateway_default_data_source == "doris_ai"
            )
            result = run_query(
                gateway,
                settings,
                metadata,
                "presto",
                1,
                authorize,
                deadline,
                submit_boundary=submit_boundary,
            )
            partitions = resolve_latest(keys, result)
            if set(partitions) != set(keys):
                raise ValueError
        quote = '"' if dialect == "Presto" else "`"

        def ident(name):
            return quote + name + quote

        sql = (
            "SELECT "
            + ", ".join(map(ident, columns))
            + " FROM "
            + ".".join(map(ident, table.split(".")))
        )
        if keys:
            sql += " WHERE " + " AND ".join(
                f"{ident(k)} = {_literal(types[k], partitions[k])}" for k in keys
            )
        sql += f" LIMIT {options.limit}"
        checked, _ = validate(
            view,
            sql,
            dialect,
            set(),
            live_schema=live_schema,
            release_id=release.release_id,
            published_digest=release.manifest_digest,
        )
        if not checked["valid"]:
            raise _denied()
        result = run_query(
            gateway,
            settings,
            checked["normalized_sql"],
            dialect.lower(),
            options.limit,
            authorize,
            deadline,
            submit_boundary=submit_boundary,
        )
        if (
            result.columns != columns
            or len(result.rows) > options.limit
            or any(set(row) != set(columns) for row in result.rows)
        ):
            raise ValueError
        rows = [[_cell(row[key]) for key in columns] for row in result.rows]
        authorize("return")
        output = SampleResult(
            table_fqn=table,
            batch_id=batch,
            release_id=release.release_id,
            columns=columns,
            rows=rows,
            partitions=partitions,
            sampled_at=_utc_now(),
        )
        audit("complete", "success")
        return output
    except AppError:
        audit("denied", "failed")
        raise
    except DtbGatewayError as exc:
        audit("gateway", "failed")
        raise AppError(
            status_code=exc.status_code, code=exc.code, message="个人取样失败，请核对授权与网关状态"
        ) from None
    except (ValueError, TypeError, KeyError):
        audit("invalid", "failed")
        raise AppError.invalid("SAMPLE_UNVERIFIED", "无法核验分区、字段或返回数据") from None
