"""Server-owned validation slots. A validation is never a grant to execute a query."""

import json
from dataclasses import dataclass
from datetime import timedelta
from uuid import uuid4

from sqlalchemy import JSON, ForeignKey, String, select
from sqlalchemy.orm import Mapped, Session, mapped_column
from sqlglot import exp, parse_one
from sqlglot.errors import SqlglotError

from semantica_agent.core.errors import AppError
from semantica_agent.db.base import Base
from semantica_agent.modules.builds.policy import digest
from semantica_agent.modules.builds.usecases import current_id
from semantica_agent.modules.builds.views import read_release
from semantica_agent.modules.chat.models import ChatRun, ChatSession
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.usecases import _as_utc, _utc_now, resolve_job_actor
from semantica_agent.modules.mcp.models import CliClarification, McpSession
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.workspace.models import McpServiceAccount

from . import targets
from .live_schema import (
    LiveSchemaCatalog,
    blocked_reason,
    catalog_from_manifest,
    referenced_tables_for_refs,
    resolve_live_schema,
)
from .summary import public_summary
from .validation import validate


class QueryPlan(Base):
    __tablename__ = "query_plans"
    slot: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64))
    user_id: Mapped[str] = mapped_column(String(64))
    release_id: Mapped[str] = mapped_column(String(32))
    mcp_session: Mapped[str | None] = mapped_column(
        ForeignKey("mcp_sessions.session_hash", ondelete="CASCADE"), unique=True
    )
    chat_session: Mapped[str | None] = mapped_column(
        ForeignKey("chat_sessions.session_id", ondelete="CASCADE")
    )
    message_id: Mapped[str | None] = mapped_column(String(64))
    selected_refs: Mapped[list] = mapped_column(JSON)
    validation: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    cli_request: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    revision: Mapped[int] = mapped_column(default=1)
    __mapper_args__ = {"version_id_col": revision}


def stale():
    return AppError.conflict("QUERY_PLAN_STALE", "计划已过期或依据已变化，请重新校验")


def web_slot(sid, mid):
    return digest(json.dumps(["chat", sid, mid]))


def web_plan(db, uid, slot, pid, *, lock=False, origin=None):
    plan = db.get(QueryPlan, slot, with_for_update=lock)
    if (
        not plan
        or plan.user_id != uid
        or not plan.chat_session
        or plan.chat_session.startswith("eval_")
        or (pid and pid != plan.project_id)
        or (origin and origin != (plan.chat_session, plan.message_id))
    ):
        raise AppError.not_found("QUERY_MESSAGE_NOT_FOUND", "查询消息不存在")
    return plan


def message_plan(chat, message_id, release_id, selected_refs):
    """Called by the message producer, never populated from user-supplied review data."""
    return QueryPlan(
        slot=web_slot(chat.session_id, message_id),
        user_id=chat.owner_user_id,
        project_id=chat.project_id,
        release_id=release_id,
        chat_session=chat.session_id,
        message_id=message_id,
        selected_refs=sorted(selected_refs),
    )


def gold_slot(run_id):
    return digest("eval-gold:" + run_id)


def evaluation_run(db, plan):
    """Only these two server-owned slots belong to an isolated evaluation question."""
    run = db.scalar(
        select(ChatRun).where(*targets.turn_scope(plan), ChatRun.is_evaluation.is_(True))
    )
    if (
        not run
        or plan.mcp_session
        or not run.session_id.startswith("eval_")
        or plan.slot not in (web_slot(run.session_id, run.message_id), gold_slot(run.run_id))
    ):
        raise stale()
    return run


def require_active(db, plan, *, now=None):
    actor = resolve_job_actor(
        db, user_id=plan.user_id, job_id=plan.slot, project_id=plan.project_id
    )
    require_permission(actor, "ask:chat", project_id=plan.project_id)
    project = db.get(Project, plan.project_id)
    if not project or project.status != "active" or project.project_type != "warehouse":
        raise stale()
    if current_id(db, plan.project_id) != plan.release_id:
        if plan.chat_session:
            raise AppError.conflict("QUERY_RELEASE_CHANGED", "发布已切换，请按当前发布重新提问")
        raise stale()
    if plan.mcp_session:
        ctx = db.get(McpSession, plan.mcp_session)
        sa = db.get(McpServiceAccount, ctx.sa_id) if ctx else None
        if (
            not sa
            or _cli_refs(db, ctx) != plan.selected_refs
            or sa.revoked_at
            or _as_utc(sa.expires_at) <= (now or _utc_now())
            or (sa.owner_user_id, sa.project_id) != (plan.user_id, plan.project_id)
            or (ctx.user_id, ctx.project_id, ctx.release_id)
            != (plan.user_id, plan.project_id, plan.release_id)
        ):
            raise stale()
    else:
        chat = db.get(ChatSession, plan.chat_session)
        evaluation = plan.chat_session.startswith("eval_")
        if evaluation:
            require_permission(actor, "eval:manage", project_id=plan.project_id)
            run = evaluation_run(db, plan)
            if run.status not in ("running", "completed"):
                raise stale()
        if (
            not chat
            or chat.lifecycle != ("evaluation" if evaluation else "active")
            or (chat.owner_user_id, chat.project_id) != (plan.user_id, plan.project_id)
        ):
            raise stale()


def _mixes_alternatives(state, plan, manifest, used):
    """Mapping proves required fields. Also exclude rejected physical roles in the same card."""
    if not any(ref.startswith("binding:") for ref in plan.selected_refs):
        return False
    with Session(state.engine) as db:
        if plan.mcp_session:
            card = db.scalar(
                select(CliClarification)
                .join(
                    McpSession, McpSession.active_clarification == CliClarification.clarification_id
                )
                .where(
                    McpSession.session_hash == plan.mcp_session,
                    CliClarification.session_hash == plan.mcp_session,
                )
            )
            options = card.options if card else []
        else:
            card = db.scalar(
                select(ChatRun.clarification).where(
                    ChatRun.session_id == plan.chat_session, ChatRun.message_id == plan.message_id
                )
            )
            options = card["options"] if card else []
    if not options:
        return False

    def origins(refs, prefix):
        items = manifest["evidence"]
        return {
            (items[ref]["table_ref"], items[ref]["column"])
            for ref in refs
            if ref.startswith(prefix) and ref in items
        }

    candidates = {ref for option in options for ref in option["selected_refs"]}
    excluded = origins(candidates, "binding:") - origins(plan.selected_refs, "binding:")
    return bool(excluded & origins(used, "field:"))


def _modeled_tables(view):
    by_folded = {}
    exact = set()
    sources = [
        *[
            (n["id"], n.get("table_ref") or n.get("payload", {}).get("table_ref"))
            for n in view.get("graph", ())
            if n.get("id", "").startswith("dataset:")
        ],
        *[
            (ref, item.get("table_ref") or item.get("payload", {}).get("table_ref"))
            for ref, item in view.get("evidence", {}).items()
            if ref.startswith("dataset:")
        ],
    ]
    for ref, table_ref in sources:
        if (
            not table_ref
            or blocked_reason(view, ref)
            or blocked_reason(view, "table:" + table_ref)
        ):
            continue
        exact.add(table_ref)
        by_folded.setdefault(table_ref.casefold(), set()).add(table_ref)
    return exact, by_folded


def referenced_tables(view, *, selected_refs=(), sql=None, dialect=None, physical_scope=None):
    tables = referenced_tables_for_refs(view, selected_refs)
    if physical_scope:
        entries = physical_scope if isinstance(physical_scope, list) else [physical_scope]
        tables.update(entry["table"] for entry in entries)
    if (
        isinstance(sql, str)
        and 0 < len(sql) <= 65536
        and dialect in ("Doris", "Presto", "doris", "presto", None)
    ):
        try:
            tree = parse_one(sql, read=dialect.lower() if dialect else None)
        except (SqlglotError, ValueError, RecursionError, OverflowError):
            return tables  # validate owns syntax diagnostics.
        exact_modeled, by_folded = _modeled_tables(view)
        for node in tree.find_all(exp.Table):
            if not (node.catalog and node.db and node.name):
                continue
            raw = ".".join((node.catalog, node.db, node.name))
            if raw in exact_modeled:
                tables.add(raw)
            else:
                matches = by_folded.get(raw.casefold(), ())
                if len(matches) == 1:
                    tables.add(next(iter(matches)))
    return tables


def live_schema_for(
    db, settings, project_id, view, *, selected_refs=(), sql=None, dialect=None, physical_scope=None
):
    if not view.get("b_version"):
        return catalog_from_manifest(view)
    tables = referenced_tables(
        view, selected_refs=selected_refs, sql=sql, dialect=dialect, physical_scope=physical_scope
    )
    return resolve_live_schema(
        db, settings, project_id, tables, expected_scope_hash=view.get("scope_hash")
    )


def evaluate(state, plan, sql, dialect, context=None):
    release = read_release(
        state.engine,
        state.settings,
        plan.project_id,
        user_id=plan.user_id,
        release_id=plan.release_id,
    )
    if context is not None:
        from semantica_agent.modules.mcp.evidence import bind

        bind(context, release)
    with Session(state.engine) as db:
        intent = targets.purpose(db, plan)
        physical_scope = intent and intent["physical_scope"]
        live_schema = live_schema_for(
            db,
            state.settings,
            plan.project_id,
            release.manifest,
            selected_refs=plan.selected_refs,
            sql=sql,
            dialect=dialect,
            physical_scope=physical_scope,
        )
    result, refs = validate(
        release.manifest,
        sql,
        dialect,
        set(plan.selected_refs),
        physical_scope=physical_scope,
        live_schema=live_schema,
        release_id=release.release_id,
        published_digest=release.manifest_digest,
        collect_scope=bool(plan.mcp_session and not plan.selected_refs and not intent),
    )
    if result.get("verified_scope"):
        result["verified_scope"] = dict(scope=result["verified_scope"], refs=refs)
    plan.validation = None
    result.update(
        request_type=intent["request_type"] if intent else "unknown",
        target_refs=[r for r in plan.selected_refs if r.startswith("metric:")],
    )
    if not intent:
        result["reason"] = targets.UNKNOWN
        if not plan.mcp_session:
            result.update(
                valid=False, normalized_sql=None, errors=result["errors"] + [targets.UNKNOWN]
            )
        if result["valid"] and isinstance(context, McpSession) and result["target_refs"]:
            from .cli_business import business_purpose_candidate

            with Session(state.engine) as db:
                plan.cli_request = business_purpose_candidate(
                    db, context, plan, release, result, sql, refs, live_schema=live_schema
                )
        return result
    if result["valid"] and _mixes_alternatives(state, plan, release.manifest, refs):
        reason = "本次查询混用了未选择的互斥口径"
        result.update(valid=False, normalized_sql=None, errors=[reason])
        result["checks"]["catalog_schema"].update(passed=False, detail=reason)
    if result["valid"]:
        normalized = result["normalized_sql"]
        plan.validation = dict(
            **intent,
            dependency_digest=result["dependency_digest"],
            target_names=[
                release.manifest["evidence"][r]["payload"].get("display_name") or r
                for r in intent["target_refs"]
            ],
            version=uuid4().hex,
            dialect=dialect,
            sql=normalized,
            sha256=digest(normalized),
            release_id=release.release_id,
            manifest=release.manifest_digest,
            mapping_commit=release.manifest["c_commit"],
            batch=live_schema.batch_id,
            selected_refs=plan.selected_refs,
            refs=refs,
            preview_limit=20,
            expires_at=int((_utc_now() + timedelta(minutes=15)).timestamp()),
        )
        if plan.chat_session or plan.mcp_session:
            from .confirmation_scope import describe

            checks = result["checks"]
            try:
                summary = describe(normalized, dialect)
            except (ValueError, KeyError, RecursionError, OverflowError):
                plan.validation = None
                result.update(valid=False, normalized_sql=None, errors=["无法核验查询范围"])
                return result
            plan.validation.update(
                **summary,
                tables=checks["catalog_schema"]["tables_verified"],
                partitions=checks["partition_filter"]["partitions_pruned"],
                checks=dict(
                    syntax=checks["syntax_readonly"],
                    catalog_schema=checks["catalog_schema"],
                    partition_filter=checks["partition_filter"],
                ),
                result_target="本次会话的个人查询工作区",
            )
            result["plan_summary"] = public_summary(plan.validation)
    return result


def invalidate_cli(db, ctx, *, pending_only=False):
    """Return the reusable slot by default, or whether a pending plan was invalidated."""
    plan = db.get(QueryPlan, digest("mcp:" + ctx.session_hash), with_for_update=True)
    if pending_only:
        from .execution import Execution

        if not plan or not (plan.validation or plan.cli_request):
            return False
        version = (plan.validation or {}).get("version")
        if version and db.scalar(
            select(Execution.query_exec_id).filter_by(slot=plan.slot, version=version)
        ):
            return False
    if plan:
        plan.validation = None
        plan.cli_request = None
        plan.revision += 1
    return True if pending_only else plan


def _cli_refs(db, ctx):
    decision = ctx.decision or {}
    if decision.get("gap_id") or decision.get("blocked"):
        raise stale()
    if ctx.active_clarification:
        card = db.get(CliClarification, ctx.active_clarification)
        if not card or card.session_hash != ctx.session_hash:
            raise stale()
        if not card.selected_option_key:
            raise AppError.conflict("CLARIFICATION_PENDING", "请本人处理挂起的澄清")
        selected = next(
            (item for item in card.options if item["key"] == card.selected_option_key), None
        )
        if not selected or not selected["can_generate_sql"] or not selected["selected_refs"]:
            raise stale()
        if decision.get("options") and selected not in decision["options"]:
            raise stale()
        return selected["selected_refs"]
    if decision.get("options"):
        raise AppError.conflict("CLARIFICATION_REQUIRED", "请先发起口径澄清")
    if decision.get("can_generate_sql") is False:
        raise stale()
    return decision.get("selected_refs", [])


def cli_validation(state, context, args):
    with Session(state.engine, expire_on_commit=False) as db, db.begin():
        refs = _cli_refs(db, context)
        version = context.release_id or current_id(db, context.project_id)
        if not version:
            raise stale()
        plan = invalidate_cli(db, context)
        if plan:
            if (plan.user_id, plan.project_id, plan.mcp_session) != (
                context.user_id,
                context.project_id,
                context.session_hash,
            ):
                raise stale()
        else:
            plan = QueryPlan(
                slot=digest("mcp:" + context.session_hash),
                user_id=context.user_id,
                project_id=context.project_id,
                release_id=version,
                mcp_session=context.session_hash,
                selected_refs=[],
            )
    if plan.release_id != version:
        raise stale()
    plan.selected_refs = refs
    result = evaluate(state, plan, args["sql"], args["dialect"], context)
    from .cli_physical import issue
    from .cli_plans import rollback_marker

    scope = result.pop("verified_scope", None)
    if plan.validation or (scope and result["valid"]):
        with Session(state.engine) as db:
            meta = dict(
                sa_id=context.sa_id,
                rollback=rollback_marker(db, plan.project_id),
                created_at=_utc_now().isoformat(),
                input_digest=digest(args["sql"]),
            )
            if plan.validation:
                plan.cli_request = dict(meta, version=plan.validation["version"])
            else:
                issue(db, context, plan, result, meta=meta, **scope)
    return result, plan


def _current_plan(state, plan):
    with Session(state.engine) as db:
        live = db.get(QueryPlan, plan.slot)
        if (
            not live
            or not live.validation
            or live.validation != plan.validation
            or live.revision != plan.revision
        ):
            raise stale()
        require_active(db, live)
        db.expunge(live)
    old = live.validation
    if old["expires_at"] <= _utc_now().timestamp():
        raise stale()
    return live


def recheck(state, plan):
    """Read current grants and slot twice. Execution must also atomically claim this version."""
    live = _current_plan(state, plan)
    old = live.validation
    result = evaluate(state, live, old["sql"], old["dialect"])
    if not live.validation and result["errors"]:
        raise AppError.conflict("QUERY_TARGET_INVALID", " · ".join(result["errors"]))
    if not live.validation or {
        k: v for k, v in old.items() if k not in {"version", "expires_at"}
    } != {k: v for k, v in live.validation.items() if k not in {"version", "expires_at"}}:
        raise stale()
    _current_plan(state, plan)
    return result


def verify_submission(db, settings, plan):
    """Repeat mutable eligibility checks after obtaining the project and plan locks."""
    intent = targets.purpose(db, plan)
    if (
        not plan.validation
        or not intent
        or any(plan.validation.get(k) != value for k, value in intent.items())
    ):
        raise stale()
    verify_scope(plan, submission_scope(db, settings, plan))


@dataclass(frozen=True)
class SubmissionScope:
    manifest: dict
    release_id: str
    published_digest: str
    live_schema: LiveSchemaCatalog

    def validation_args(self):
        return dict(
            live_schema=self.live_schema,
            release_id=self.release_id,
            published_digest=self.published_digest,
        )


def frozen_tables(plan):
    """Server-verified origins for listing cards without parsing their SQL again."""
    meta = plan.cli_request or {}
    proof = plan.validation or meta.get("physical", meta)
    tables = set(proof.get("tables", ()))
    tables.update(r[6:] for r in proof.get("refs", ()) if r.startswith("table:"))
    tables.update(item["table"] for item in proof.get("scope", ()))
    return tables


def submission_scope(db, settings, plan, *, tables=None, extra_refs=()):
    from semantica_agent.modules.builds.policy import published_row, restrict
    from semantica_agent.modules.builds.release_projection import project_release
    from semantica_agent.modules.builds.usecases import check_scope
    from semantica_agent.modules.builds.views import live_source_restrictions

    pid = plan.project_id
    row = published_row(db, pid, plan.release_id)
    if not row or digest(row.manifest) != row.published_digest:
        raise stale()
    manifest = project_release(json.loads(row.manifest))
    if manifest.get("b_version"):
        check_scope(db, settings, pid, manifest)
    _, restricted = live_source_restrictions(db, pid, manifest, actor_user_id=plan.user_id)
    restrict(manifest, restricted)
    meta = plan.cli_request or {}
    proof = plan.validation or meta.get("physical", meta)
    if tables is None:
        schema = live_schema_for(
            db,
            settings,
            pid,
            manifest,
            selected_refs=plan.selected_refs,
            sql=proof.get("sql"),
            dialect=proof.get("dialect"),
            physical_scope=proof.get("physical_scope", proof.get("scope")),
        )
    elif manifest.get("b_version"):
        needed = set(tables) | frozen_tables(plan)
        needed |= referenced_tables_for_refs(
            manifest, set(plan.selected_refs) | set(proof.get("refs", ())) | set(extra_refs)
        )
        schema = resolve_live_schema(
            db, settings, pid, needed, expected_scope_hash=manifest.get("scope_hash")
        )
    else:
        schema = catalog_from_manifest(manifest)
    return SubmissionScope(manifest, plan.release_id, row.published_digest, schema)


def verify_scope(plan, scope):
    v = plan.validation
    manifest = scope.manifest
    if (
        not v
        or plan.release_id != scope.release_id
        or v["release_id"] != scope.release_id
        or v["manifest"] != scope.published_digest
        or v["batch"] != scope.live_schema.batch_id
        or v["mapping_commit"] != manifest["c_commit"]
    ):
        raise stale()
    if (plan.cli_request or {}).get("kind") == targets.KIND:
        from .cli_business import verify_proofs

        verify_proofs(plan.cli_request, scope)
    result, refs = validate(
        manifest,
        v["sql"],
        v["dialect"],
        set(plan.selected_refs),
        physical_scope=v.get("physical_scope"),
        **scope.validation_args(),
    )
    if (
        not result["valid"]
        or result["normalized_sql"] != v["sql"]
        or refs != v["refs"]
        or v.get("dependency_digest") != result["dependency_digest"]
        or v["selected_refs"] != plan.selected_refs
    ):
        raise stale()
