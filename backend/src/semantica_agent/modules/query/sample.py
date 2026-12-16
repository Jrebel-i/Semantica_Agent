"""Explicit personal sampling. Never publish business rows or use the project pull key."""

import hashlib
import math
import re
import time
from datetime import date, datetime

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from semantica_agent.core.errors import AppError
from semantica_agent.core.request_context import current_request_id
from semantica_agent.modules.builds.usecases import current_id
from semantica_agent.modules.builds.views import read_release
from semantica_agent.modules.credentials.usecases import (
    PURPOSE_USER_DTB_DEV_KEY,
    resolve_credential_secret,
)
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.usecases import _record_audit, _utc_now
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.warehouse.gateway import DtbGatewayError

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
    return AppError(status_code=403, code="SAMPLE_DENIED", message="表或字段不在当前取样范围内")


def _columns(view, table, options):
    mapping = Mapping(view)
    if not mapping.datasets[table]:
        raise _denied()
    schema = mapping.nodes["table:" + table]["payload"]
    allowed = []
    for field in schema["columns"]:
        name = field["name"]
        if field["partition_status"] == "unknown":
            raise ValueError
        if any(
            mapping.datasets[table].intersection(mapping.items[ref]["sources"])
            for ref in mapping.fields[table, name]
        ):
            allowed.append(name)
    selected = options.columns if options.columns is not None else allowed[:15]
    partitions = schema["partition_columns"]
    if (
        not selected
        or len(set(selected)) != len(selected)
        or not set(selected + partitions) <= set(allowed)
        or any(
            not re.fullmatch("[a-zA-Z_][a-zA-Z0-9_]*", key)
            for key in [*table.split("."), *selected, *partitions]
        )
    ):
        raise _denied()
    types = {field["name"]: field["data_type"] for field in schema["columns"]}
    return selected, {key: types[key] for key in partitions}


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

    from .sample_gateway import latest_partition_sql, resolve_latest, run_query

    engine = state.engine
    settings = state.settings
    deadline = time.monotonic() + min(settings.dtb_pull_deadline_seconds, 60)

    web = isinstance(context, TurnSession)
    actor_key = context.run_id if web else context.sa_id if context else None
    target = hashlib.sha256(f"{pid}:{table}".encode()).hexdigest()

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
                raise AppError(
                    status_code=422,
                    code="PROJECT_NO_WAREHOUSE_ZONE",
                    message="纯知识项目不支持物理取样",
                )
        release = read_release(
            engine, settings, pid, user_id=uid, release_id=context.release_id if context else None
        )
        if context:
            from semantica_agent.modules.mcp.evidence import bind

            bind(context, release)
        view = release.manifest
        batch = view["b_version"]
        if not context and options.batch_id != batch:
            raise AppError(
                status_code=409, code="SAMPLE_VERSION_CHANGED", message="请切换到当前发布的表版本"
            )
        columns, types = _columns(view, table, options)
        keys = list(types)
        dialect = view["policy"]["dialect"]
        if dialect not in ("Doris", "Presto"):
            raise ValueError
        fingerprint = None

        def authorize(stage):
            nonlocal fingerprint
            access()
            with Session(engine) as db:
                if context:
                    active = db.get(type(context), context.session_hash)
                    if not active or active.revision != context.revision:
                        raise _denied()
                project = db.get(Project, pid)
                if (
                    not project
                    or project.status != "active"
                    or project.project_type != "warehouse"
                    or current_id(db, pid) != release.release_id
                ):
                    raise _denied()
            if stage != "poll":
                live = read_release(engine, settings, pid, user_id=uid)
                if live.release_id != release.release_id or _columns(
                    live.manifest, table, options
                ) != (columns, types):
                    raise _denied()
            credential = resolve_credential_secret(
                engine, settings, owner_type="user", owner_id=uid, purpose=PURPOSE_USER_DTB_DEV_KEY
            )
            marker = hashlib.sha256(credential.secret.encode()).digest()
            if fingerprint is not None and marker != fingerprint:
                raise _denied()
            fingerprint = marker
            if stage != "return":
                audit(stage, "authorized")
            return credential.secret

        gateway = state.dtb_gateway_client
        partitions = {}
        if keys:
            metadata = latest_partition_sql(
                table, keys, catalog_by_type=settings.dtb_gateway_default_data_source == "doris_ai"
            )
            result = run_query(gateway, settings, metadata, "presto", 1, authorize, deadline)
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
        checked, _ = validate(view, sql, dialect, set())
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
        raise AppError(
            status_code=422, code="SAMPLE_UNVERIFIED", message="无法核验分区、字段或返回数据"
        ) from None
