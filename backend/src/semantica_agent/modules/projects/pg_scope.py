"""Project registration and authorized transactions for the PostgreSQL search backend."""

import json
import re
from contextlib import contextmanager
from typing import Literal, get_args

from sqlalchemy import Engine, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.usecases import _as_utc, _utc_now, resolve_job_actor
from semantica_agent.modules.jobs.models import BackgroundJob

from .models import Project

SearchPermission = Literal["ask:chat", "knowledge:assets", "retrieval:debug", "builds:manage"]

_RUNTIME = "semantica_runtime"
_BUILDER = "semantica_builder"

_SERVER = text("""
SELECT current_setting('server_version_num')::integer, current_setting('server_version'),
       max(extversion) FILTER (WHERE extname='vector'),
       max(extversion) FILTER (WHERE extname='pg_trgm')
FROM pg_extension
WHERE extname IN ('vector','pg_trgm') AND extnamespace='public'::regnamespace
""")
_ROLES = text("""
SELECT r.rolname, current_user AS connection_role,
       has_schema_privilege(r.oid,'semantica_search','USAGE') AS usable,
       NOT (r.rolsuper OR r.rolbypassrls OR r.rolcreaterole OR r.rolcreatedb OR r.rolreplication
           OR NOT r.rolcanlogin OR current_user <> session_user
           OR has_schema_privilege(r.oid,'semantica_search','CREATE')
           OR EXISTS (SELECT 1 FROM pg_auth_members m WHERE m.member=r.oid)) AS safe
FROM pg_roles r WHERE r.rolname IN ('semantica_runtime','semantica_builder')
""")
# Privileges depend on the table and role, not the number of policies on the table.
# Treat NULL as a failed check for either login, just as for separate result rows.
_POLICIES = text("""
WITH acl AS MATERIALIZED (
SELECT n.nspname, c.relname, count(*)=2 AND bool_and((
       c.relrowsecurity AND c.relforcerowsecurity AND c.relkind='r'
       AND c.relowner <> r.oid AND row_security_active(c.oid)
       AND has_table_privilege(r.oid,c.oid,'SELECT')
       AND NOT has_table_privilege(r.oid,c.oid,'TRUNCATE,TRIGGER')
       AND has_table_privilege(r.oid,c.oid,'DELETE') =
           ((r.rolname='semantica_builder' AND c.relname IN
              ('knowledge_candidates','knowledge_search_cards','knowledge_embeddings'))
             OR (r.rolname='semantica_runtime' AND c.relname='release_holders'))
       AND NOT has_any_column_privilege(r.oid,c.oid,'REFERENCES')
       AND NOT EXISTS (
           SELECT 1 FROM pg_attribute a
           WHERE a.attrelid=c.oid AND a.attnum>0 AND NOT a.attisdropped
             AND has_column_privilege(r.oid,c.oid,a.attnum,'UPDATE') <>
                (r.rolname='semantica_builder' AND c.relname='knowledge_candidates'
                 AND a.attname='sealed')
       )
       AND has_any_column_privilege(r.oid,c.oid,'INSERT') =
           has_table_privilege(r.oid,c.oid,'INSERT')
       AND has_table_privilege(r.oid,c.oid,'INSERT') =
           ((r.rolname='semantica_runtime') = (c.relname IN ('projects','release_holders')))
    ) IS TRUE) AS safe
FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
CROSS JOIN pg_roles r
WHERE n.nspname='semantica_search' AND c.relname = ANY(:tables)
AND r.rolname IN ('semantica_runtime','semantica_builder')
GROUP BY n.nspname, c.relname
)
SELECT a.relname,p.policyname,p.qual,p.with_check,p.cmd,p.roles,p.permissive,a.safe
FROM acl a JOIN pg_policies p ON p.schemaname=a.nspname AND p.tablename=a.relname
""")


_EVOLUTION_TABLES = (
    "zone_b_grain_declarations",
    "project_evolution_policies",
    "project_daily_budgets",
    "evolution_cases",
    "evolution_signals",
    "evolution_case_signals",
    "evolution_revision_sources",
    "evolution_rejections",
    "domain_assignments",
    "cli_evolution_clues",
    "zone_c_commit_groups",
    "zone_c_commit_group_members",
    "coldstart_sql_templates",
    "evolution_verification_runs",
    "evolution_governance_audits",
)
_BUILDER_COLUMNS = {
    "zone_b_grain_declarations": (
        "project_id",
        "declaration_id",
        "batch_id",
        "table_fqn",
        "scope_hash",
        "schema_core_hash",
        "grain_digest",
        "state",
        "version",
    ),
    "zone_c_commit_groups": (
        "project_id",
        "group_id",
        "state",
        "base_c_commit",
        "committed_sha",
        "sealed_digest",
        "member_count",
    ),
    "zone_c_commit_group_members": (
        "project_id",
        "group_id",
        "proposal_id",
        "revision",
        "revision_id",
        "decision_id",
        "approved_by_user_id",
        "manifest_sha256",
        "evidence_sha256",
        "state",
    ),
}
_EVOLUTION_ACL = text("""
SELECT c.relname, bool_and((
    c.relowner = (SELECT relowner FROM pg_class WHERE oid='semantica_search.projects'::regclass)
    AND c.relowner <> r.oid AND c.relkind='r' AND c.relrowsecurity AND c.relforcerowsecurity
    AND row_security_active(c.oid)
    AND has_schema_privilege(r.oid,n.oid,'USAGE') AND NOT has_schema_privilege(r.oid,n.oid,'CREATE')
    AND NOT has_table_privilege(r.oid,c.oid,'DELETE,TRUNCATE,TRIGGER,REFERENCES')
    AND CASE WHEN current_setting('server_version_num')::int >= 170000 THEN
        NOT has_table_privilege(r.oid,c.oid,'MAINTAIN') ELSE true END
    AND NOT has_any_column_privilege(r.oid,c.oid,'REFERENCES')
    AND has_table_privilege(r.oid,c.oid,'SELECT') = (r.rolname='semantica_runtime')
    AND has_table_privilege(r.oid,c.oid,'INSERT') = (r.rolname='semantica_runtime')
    AND has_table_privilege(r.oid,c.oid,'UPDATE') = (r.rolname='semantica_runtime')
    AND (r.rolname='semantica_runtime' OR
        (NOT has_any_column_privilege(r.oid,c.oid,'INSERT,UPDATE')
         AND NOT has_any_column_privilege(r.oid,c.oid,'SELECT WITH GRANT OPTION')))
) IS TRUE) AND count(*)=2 AS safe,
ARRAY(SELECT a.attname FROM pg_attribute a
      WHERE a.attrelid=c.oid AND a.attnum>0 AND NOT a.attisdropped
      AND has_column_privilege('semantica_builder',c.oid,a.attnum,'SELECT')) AS readable
FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace CROSS JOIN pg_roles r
WHERE n.nspname='semantica_evolution' AND c.relkind IN ('r','p')
AND r.rolname IN ('semantica_runtime','semantica_builder') GROUP BY c.oid, c.relname
""")


def _preflight_evolution(db):
    tables = list(_EVOLUTION_TABLES)
    rows = db.execute(_EVOLUTION_ACL).all()
    if {row.relname for row in rows} != set(tables) or not all(
        row.safe and set(row.readable) == set(_BUILDER_COLUMNS.get(row.relname, ())) for row in rows
    ):
        raise _failure("演进表角色或项目隔离未通过核验")

    general = "(current_setting('semantica.evolution_scope'::text, true) = 'authorized'::text)"

    def predicate(role, scope=general):
        return (
            "(((project_id)::text = NULLIF("
            "current_setting('semantica.project_id'::text, true), ''::text)) "
            f"AND {scope} AND (CURRENT_USER = '{role}'::name))"
        )

    runtime = predicate(_RUNTIME)
    grain, *governance = tables
    expected = {
        (table, "evolution_project_scope"): ("ALL", runtime, runtime) for table in governance
    }
    budget = predicate(
        _RUNTIME, "(current_setting('semantica.budget_scope'::text, true) = 'job_budget'::text)"
    )
    expected["project_evolution_policies", "budget_runtime_policy_read"] = ("SELECT", budget, None)
    expected["project_daily_budgets", "budget_runtime_ledger"] = ("ALL", budget, budget)
    setting = "current_setting('semantica.grain_scope'::text, true)"
    read = predicate(
        _RUNTIME, f"(({setting} = ANY (ARRAY['read'::text, 'write'::text])) OR {general})"
    )
    write = predicate(_RUNTIME, f"(({setting} = 'write'::text) OR {general})")
    expected[grain, "grain_runtime_read"] = ("SELECT", read, None)
    expected[grain, "grain_runtime_insert"] = ("INSERT", None, write)
    expected[grain, "grain_runtime_update"] = ("UPDATE", write, write)
    for table in _BUILDER_COLUMNS:
        expected[table, "evolution_builder_read"] = ("SELECT", predicate(_BUILDER), None)
    policies = db.execute(
        text("""
        SELECT tablename,policyname,roles,permissive,cmd,qual,with_check FROM pg_policies
        WHERE schemaname='semantica_evolution' AND tablename = ANY(:tables)
    """),
        {"tables": tables},
    )
    for row in policies:
        if (
            row.roles != ["public"]
            or row.permissive != "PERMISSIVE"
            or (row.cmd, row.qual, row.with_check)
            != expected.pop((row.tablename, row.policyname), None)
        ):
            raise _failure("演进表策略未通过核验")
    if expected:
        raise _failure("演进表策略缺失")


def authorize_evolution_scope(
    db: Session, *, project_id: str, actor_user_id: str | None = None, action: str = "read"
) -> None:
    """Recheck project access without changing the transaction's search release."""
    if not isinstance(project_id, str) or not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", project_id
    ):
        raise ValueError("Invalid evolution project_id")
    if (
        not isinstance(actor_user_id, str)
        or not actor_user_id.strip()
        or action not in ("read", "write", "budget", "build")
    ):
        raise _failure("演进操作或用户身份无效")
    actor = resolve_job_actor(db, user_id=actor_user_id, job_id="evolution", project_id=project_id)
    building = action == "build"
    require_permission(
        actor, "builds:manage" if building else "distill:manage", project_id=project_id
    )
    project = db.get(Project, project_id, populate_existing=True)
    if not project or project.status != "active":
        raise AppError.conflict("PROJECT_NOT_READY", "项目不可用")
    if db.get_bind().dialect.name == "postgresql":
        # Use a Connection-level SAVEPOINT so preflight/GUC binding does not
        # emit spurious ORM Session.after_commit events mid-transaction.
        with db.connection().begin_nested():
            preflight(db, _BUILDER if building else _RUNTIME)
            _preflight_evolution(db)
            _bind_project(db, project_id)
            _verify(db, project)
            db.execute(text("SELECT set_config('semantica.evolution_scope','authorized',true)"))


def _runtime_evolution_binding(db, pid, *, require_active=True):
    project = db.get(Project, pid)
    if not project or (require_active and project.status != "active"):
        raise AppError.conflict("PROJECT_NOT_READY", "项目不可用")
    if db.get_bind().dialect.name == "postgresql":
        preflight(db, _RUNTIME)
        _preflight_evolution(db)
        _bind_project(db, pid)
        _verify(db, project)
        db.execute(text("SELECT set_config('semantica.evolution_scope','authorized',true)"))
    return project


@contextmanager
def evolution_read_scope(db, *, project_id, actor_user_id, permission):
    """Use a rollback-only savepoint so even successful checks cannot retain write GUCs."""
    if permission not in (*get_args(SearchPermission), "distill:manage") or not actor_user_id:
        raise _failure()
    with db.no_autoflush:
        actor = resolve_job_actor(
            db, user_id=actor_user_id, job_id="evolution_read", project_id=project_id
        )
        require_permission(actor, permission, project_id=project_id)
        savepoint = (
            db.connection().begin_nested() if db.get_bind().dialect.name == "postgresql" else None
        )
        try:
            yield _runtime_evolution_binding(db, project_id)
        finally:
            if savepoint is not None:
                savepoint.rollback()


def authorize_commit_group_hold_check(
    db, *, project_id, actor_user_id, permission="knowledge:assets"
):
    return evolution_read_scope(
        db, project_id=project_id, actor_user_id=actor_user_id, permission=permission
    )


@contextmanager
def authorize_cli_clue_owner_scope(db, *, project_id, actor_user_id):
    """Bound owner transaction. Callers filter every receipt by both project and owner."""
    actor = resolve_job_actor(
        db, user_id=actor_user_id, job_id="cli_contribution", project_id=project_id
    )
    require_permission(actor, "ask:chat", project_id=project_id)
    if db.get_bind().dialect.name != "postgresql":
        yield _runtime_evolution_binding(db, project_id)
        return
    with db.begin_nested():
        previous = db.scalar(text("SELECT current_setting('semantica.evolution_scope', true)"))
        yield _runtime_evolution_binding(db, project_id)
        db.flush()
        db.execute(
            text("SELECT set_config('semantica.evolution_scope',:prior,true)"),
            {"prior": previous or ""},
        )


def alignment_batch_key(version, number):
    if type(number) is not int or not 1 <= number <= 2147483647:
        raise ValueError("Invalid alignment batch")
    return f"alignment:{version}" if number == 1 else f"alignment:{version}:batch:{number}"


def valid_alignment_job(row, payload):
    try:
        number = payload.get("batch", 1)
        expected = {"b_version": row.input_version}
        if number != 1:
            expected["batch"] = number
        return (
            row.dedupe_key == alignment_batch_key(row.input_version, number) and payload == expected
        )
    except (ValueError, AttributeError):
        return False


@contextmanager
def alignment_import_scope(db, batch):
    """Only a newly imported batch with its matching S07 outbox event can bind this scope."""
    from semantica_agent.modules.warehouse.publication import latest_success

    pid = batch.project_id
    current = latest_success(db, pid, summary=True)
    event = db.get(BackgroundJob, batch.build_job_id)
    if (
        not current
        or current.batch_id != batch.batch_id
        or current.snapshot_status != "imported"
        or current.build_job_id != batch.build_job_id
        or not event
        or event.project_id != pid
        or event.kind != "s07_build"
        or event.state != "pending_dispatch"
        or json.loads(event.payload_json)
        != {
            "project_id": pid,
            "batch_id": current.batch_id,
            "scope_hash": current.scope_hash,
            "manifest_sha256": current.manifest_sha256,
        }
    ):
        raise _failure("自动对齐批次无效")
    pg = db.get_bind().dialect.name == "postgresql"
    if pg:
        previous = db.scalar(text("SELECT current_setting('semantica.evolution_scope', true)"))
    yield _runtime_evolution_binding(db, pid)
    db.flush()
    if pg:
        db.execute(
            text("SELECT set_config('semantica.evolution_scope',:prior,true)"),
            {"prior": previous or ""},
        )


def authorize_alignment_job_scope(db, job):
    """Bind a persisted, live alignment attempt for policy checks and denial audits.

    The worker still needs current D+K grants before reading any alignment inputs.
    """
    from semantica_agent.modules.jobs.usecases import live_attempt

    row = db.scalar(
        select(BackgroundJob).where(
            live_attempt(job.job_id, job.lease_token, job.attempt, _utc_now()),
            BackgroundJob.kind == "evolution.auto_alignment",
            BackgroundJob.project_id == job.project_id,
            BackgroundJob.user_id == job.user_id,
            BackgroundJob.input_version == job.input_version,
            BackgroundJob.dedupe_key == job.dedupe_key,
        )
    )
    if (
        row is None
        or not valid_alignment_job(row, job.payload)
        or json.loads(row.payload_json) != job.payload
    ):
        raise AppError.conflict("AUTO_ALIGNMENT_LEASE_LOST", "自动对齐任务租约已失效")
    # An archived project still needs the denial receipt for an already queued job.
    return _runtime_evolution_binding(db, job.project_id, require_active=False)


def authorize_commit_cleanup(db, *, project_id, job_id, group_id):
    """Only a persisted commit job can authorize cleanup after its executor loses access."""
    job = db.scalar(
        select(BackgroundJob).filter_by(
            project_id=project_id,
            job_id=job_id,
            kind="zone_c_commit",
            dedupe_key="zone_c_commit:group:" + group_id,
        )
    )
    if (
        not job
        or json.loads(job.payload_json).get("group_id") != group_id
        or job.state == "succeeded"
    ):
        raise _failure("提交组任务归属无效")
    return _runtime_evolution_binding(db, project_id)


def authorize_job_budget_scope(
    db: Session,
    *,
    project_id: str,
    job_id: str,
    lease_token: str | None,
    attempt: int,
    settle_only: bool = False,
    recovery: bool = False,
) -> BackgroundJob:
    """Authorize only accounting for one persisted feedback or regeneration attempt."""
    if (
        not isinstance(project_id, str)
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", project_id)
        or not isinstance(job_id, str)
        or not job_id.strip()
        or len(job_id) > 64
        or type(attempt) is not int
        or attempt <= 0
        or type(settle_only) is not bool
        or type(recovery) is not bool
    ):
        raise ValueError("Invalid project budget lease")
    if recovery:
        if not settle_only or lease_token is not None:
            raise ValueError("Invalid project budget lease")
    elif not isinstance(lease_token, str) or not lease_token.strip() or len(lease_token) > 64:
        raise ValueError("Invalid project budget lease")
    job = db.get(BackgroundJob, job_id, populate_existing=True)
    project = db.get(Project, project_id, populate_existing=True)
    if (
        not project
        or not job
        or job.project_id != project_id
        or job.kind not in ("feedback.draft", "distillation.regenerate")
    ):
        raise _failure("预算任务租约不匹配")
    if settle_only:
        # A recovered or retried attempt clears lease_token or advances job.attempt.
        # Settlement still verifies the original token hash and attempt in the ledger entry.
        if attempt > job.attempt:
            raise _failure("预算任务租约不匹配")
        if (
            recovery
            and job.state == "running"
            and job.attempt == attempt
            and job.lease_token is not None
        ):
            raise _failure("预算任务仍在运行")
    else:
        if (
            project.status != "active"
            or job.state != "running"
            or job.lease_token != lease_token
            or job.attempt != attempt
            or not job.lease_until
            or _as_utc(job.lease_until) <= _utc_now()
        ):
            raise _failure("预算任务租约失效")
        actor = resolve_job_actor(db, user_id=job.user_id, job_id=job_id, project_id=project_id)
        require_permission(actor, "ask:chat", project_id=project_id)
        payload = json.loads(job.payload_json)
        if not isinstance(payload, dict):
            raise _failure("预算任务参数无效")
        if job.kind == "distillation.regenerate" or payload.get("retry"):
            require_permission(actor, "distill:manage", project_id=project_id)
    if db.get_bind().dialect.name == "postgresql":
        with db.begin_nested():
            preflight(db, _RUNTIME)
            _preflight_evolution(db)
            _bind_project(db, project_id)
            _verify(db, project)
            db.execute(text("SELECT set_config('semantica.budget_scope','job_budget',true)"))
    return job


def authorize_grain_scope(
    db: Session,
    *,
    project_id: str,
    actor_user_id: str | None,
    permission: str = "knowledge:assets",
    write: bool = False,
) -> None:
    """Grant only grain access in this transaction, preserving any existing write scope."""
    if not isinstance(project_id, str) or not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", project_id
    ):
        raise ValueError("Invalid evolution project_id")
    if (
        not isinstance(actor_user_id, str)
        or not actor_user_id.strip()
        or type(write) is not bool
        or not isinstance(permission, str)
        or (write and permission != "knowledge:assets")
        or permission
        not in (
            "ask:chat",
            "knowledge:assets",
            "retrieval:debug",
            "builds:manage",
            "distill:manage",
        )
    ):
        raise _failure("演进操作或用户身份无效")
    with db.no_autoflush:
        actor = resolve_job_actor(
            db, user_id=actor_user_id, job_id="evolution_grain", project_id=project_id
        )
        require_permission(actor, permission, project_id=project_id)
        # Fetch scalar columns so read-only callers never mutate or overwrite ORM identity state.
        project = db.execute(
            select(Project.project_id, Project.status, Project.owner_token).where(
                Project.project_id == project_id
            )
        ).one_or_none()
        if not project or project.status != "active":
            raise AppError.conflict("PROJECT_NOT_READY", "项目不可用")
        if db.get_bind().dialect.name != "postgresql":
            return
        # Connection-level savepoint avoids Session.flush() inside read-only no_autoflush callers.
        with db.connection().begin_nested():
            preflight(db, _RUNTIME)
            _preflight_evolution(db)
            _bind_project(db, project_id)
            _verify(db, project)
            db.execute(
                text("""
                    SELECT set_config('semantica.grain_scope', :scope, true)
                    WHERE current_setting('semantica.grain_scope', true) IS DISTINCT FROM 'write'
                """),
                {"scope": "write" if write else "read"},
            )


def _failure(reason: str = "PostgreSQL 角色、RLS 或写入策略未通过核验"):
    return AppError(
        status_code=502,
        code="PROJECT_PG_CHECK_FAILED",
        message=reason,
    )


def preflight(session: Session, role: str, *, dimensions: tuple[int, ...] = ()) -> dict[str, str]:
    """Only inspect installed features. Generated search columns require PG 12 or later."""
    if session.get_bind().dialect.name != "postgresql":
        raise _failure("当前连接不是 PostgreSQL")
    version, server, vector, trgm = session.execute(_SERVER).one()
    if version < 120000:
        raise _failure("PostgreSQL 版本不支持生成列，至少需要 12")
    for name, installed in (("vector", vector), ("pg_trgm", trgm)):
        if installed is None:
            raise _failure(f"请由数据库管理员在 public 安装 {name} 扩展")
    roles = session.execute(_ROLES).all()
    if len(roles) != 2 or not all(r.safe and r.usable and r.connection_role == role for r in roles):
        raise _failure("PostgreSQL 运行或构建角色权限不符合隔离要求")
    if not session.scalar(text("SELECT public.similarity('a','a')=1")):
        raise _failure("pg_trgm 不可用")
    for dim in dimensions or (1,):
        if type(dim) is not int or not 1 <= dim <= 16000:
            raise _failure("PostgreSQL 向量维度必须为 1 至 16000 的整数")
        if (
            session.scalar(
                text("""
            SELECT public.vector_dims(CAST(array_fill(1::real, ARRAY[:dim]) AS public.vector))
        """),
                {"dim": dim},
            )
            != dim
        ):
            raise _failure("vector 不支持指定维度")
    project = (
        "((project_id)::text "
        "= NULLIF(current_setting('semantica.project_id'::text, true), ''::text))"
    )
    release = (
        "((release_id)::text "
        "= NULLIF(current_setting('semantica.release_id'::text, true), ''::text))"
    )
    cache = {"knowledge_search_cards": "card_hash", "knowledge_embeddings": "embedding_hash"}
    bound = {
        "knowledge_candidates",
        "knowledge_release_items",
        "knowledge_dim_values",
        "zone_c_approved_join_proofs",
    }
    guards = session.scalars(
        text("""
        SELECT c.relname FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid
         WHERE c.relnamespace='semantica_search'::regnamespace AND t.tgenabled IN ('O','A')
           AND t.tgname='guard_candidate'
           AND t.tgfoid='semantica_search.guard_candidate()'::regprocedure
           AND t.tgtype=CASE WHEN c.relname='knowledge_candidates' THEN 19 ELSE 7 END
    """)
    ).all()
    if set(guards) != bound:
        raise _failure()
    tables = {"projects", "releases", "release_holders", *cache, *bound}
    expected = {}
    for table in tables:
        predicate = (
            project if table in cache or table == "projects" else f"({project} AND {release})"
        )
        expected[table, "project_scope"] = ("PERMISSIVE", "ALL", predicate, predicate)
        if table in bound:
            expected[table, "write_candidate"] = (
                "RESTRICTIVE",
                "INSERT",
                None,
                "(NOT (EXISTS ( SELECT FROM semantica_search.releases)))",
            )
        if table in bound or table in cache:
            query = "SELECT FROM semantica_search.releases"
            if table in cache:
                key = cache[table]
                query = (
                    "SELECT FROM semantica_search.knowledge_release_items i "
                    f"WHERE ((i.{key})::text = ({table}.{key})::text)"
                )
            visible = f"((CURRENT_USER = 'semantica_builder'::name) OR (EXISTS ( {query})))"
            expected[table, "published_only"] = ("RESTRICTIVE", "SELECT", visible, None)
    for table in cache:
        expected[table, "retire_orphans"] = (
            "RESTRICTIVE",
            "DELETE",
            "(NULLIF(current_setting('semantica.retiring'::text, true), ''::text) "
            "= current_setting('semantica.release_id'::text, true))",
            None,
        )
    expected["knowledge_candidates", "unpublished_only"] = (
        "RESTRICTIVE",
        "DELETE",
        "((NOT (EXISTS ( SELECT FROM semantica_search.releases))) OR "
        "((release_id)::text = current_setting('semantica.retiring'::text, true)))",
        None,
    )
    rows = session.execute(_POLICIES, {"tables": sorted(tables)}).all()
    for row in rows:
        key = row.relname, row.policyname
        actual = (
            row.permissive,
            row.cmd,
            " ".join(row.qual.split()) if row.qual else None,
            " ".join(row.with_check.split()) if row.with_check else None,
        )
        if not row.safe or row.roles != ["public"] or actual != expected.pop(key, None):
            raise _failure()
    if expected:
        raise _failure()

    return {"server_version": server, "pg_trgm": trgm, "vector": vector}


def _bind_project(session: Session, pid: str):
    if not pid:
        raise _failure("项目不能为空")
    bound = session.scalar(
        text("""
        SELECT set_config('semantica.project_id', :pid, true)
        WHERE COALESCE(NULLIF(current_setting('semantica.project_id', true), ''), :pid) = :pid
    """),
        {"pid": pid},
    )
    if bound != pid:
        raise _failure("事务内不可切换项目")


def _bind(session: Session, pid: str, release: str = ""):
    _bind_project(session, pid)
    session.execute(
        text("SELECT set_config('semantica.release_id',:release,true)"), {"release": release}
    )


def _verify(session: Session, project: Project):
    owner = session.scalar(
        text("SELECT owner_token FROM semantica_search.projects WHERE project_id=:pid"),
        {"pid": project.project_id},
    )
    if not owner or owner != project.owner_token:
        raise AppError.conflict("PROJECT_PG_OWNER_CONFLICT", "无法确认 PostgreSQL 项目归属")


def register(session: Session, project: Project, *, restore: bool = False):
    try:
        preflight(session, _RUNTIME)
        _bind(session, project.project_id)
        if not restore:
            session.execute(
                text(
                    "INSERT INTO semantica_search.projects(project_id,owner_token) "
                    "VALUES (:pid,:owner) ON CONFLICT (project_id) DO NOTHING"
                ),
                {"pid": project.project_id, "owner": project.owner_token},
            )
        _verify(session, project)
    except SQLAlchemyError as exc:
        raise _failure() from exc


def authorize_scope(
    session: Session,
    *,
    user_id: str,
    project_id: str,
    release_id: str,
    permission: SearchPermission,
    building: bool,
) -> None:
    """Bind an already open read or publication transaction after a fresh permission check."""
    if (
        not release_id
        or permission not in get_args(SearchPermission)
        or (building and permission != "builds:manage")
    ):
        raise _failure()
    actor = resolve_job_actor(session, user_id=user_id, job_id="pg_search", project_id=project_id)
    require_permission(actor, permission, project_id=project_id)
    project = session.get(Project, project_id)
    if not project or project.status != "active":
        raise AppError.conflict("PROJECT_NOT_READY", "项目未开通 PostgreSQL 检索")
    preflight(session, _BUILDER if building else _RUNTIME)
    if not building:
        # Shared for the entire authenticated read, including exception paths.
        session.execute(
            text("""
            SELECT pg_advisory_xact_lock_shared(hashtext(:pid), hashtext(:rid))
        """),
            dict(pid=project_id, rid=release_id),
        )
    _bind(session, project_id, release_id)
    _verify(session, project)


@contextmanager
def search_transaction(
    engine: Engine,
    *,
    user_id: str,
    project_id: str,
    release_id: str,
    permission: SearchPermission,
):
    """Never expose a pooled connection before fresh authorization, version and ownership checks."""
    from semantica_agent.modules.builds.policy import baseline

    building = permission == "builds:manage"
    with create_session_factory(engine).begin() as session:
        authorize_scope(
            session,
            user_id=user_id,
            project_id=project_id,
            release_id=release_id,
            permission=permission,
            building=building,
        )
        baseline(session, project_id, release_id)
        if not building:
            if not session.scalar(
                text(
                    "SELECT 1 FROM semantica_search.releases "
                    "WHERE project_id=:pid AND release_id=:rid"
                ),
                {"pid": project_id, "rid": release_id},
            ):
                raise AppError.not_found("RELEASE_NOT_FOUND", "未找到指定发布")
        yield session
