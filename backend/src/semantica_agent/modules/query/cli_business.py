"""Owner-only business purpose for one direct CLI metric, before SQL approval."""

import json
from datetime import datetime
from uuid import uuid4

from pydantic import BaseModel
from sqlalchemy import select

from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.builds.models import Build
from semantica_agent.modules.builds.policy import digest
from semantica_agent.modules.iam.models import IamRole, IamUser
from semantica_agent.modules.iam.usecases import _as_utc, _utc_now
from semantica_agent.modules.mcp.models import McpSession
from semantica_agent.modules.projects.models import ProjectMember
from semantica_agent.modules.workspace.models import McpServiceAccount

from . import cli_plans, plans
from .mapping import Mapping
from .targets import KIND

NOTICE = (
    "请本人在工作台顶栏铃铛确认本次业务指标目的，随后单独确认 SQL 执行计划。"
    "完成后返回原 MCP 会话执行。"
)
_MUTABLE = {
    "purpose_sha256",
    "status",
    "confirmed_at",
    "login_id",
    "version",
    "credential",
    "approval",
}


class BusinessRequest(BaseModel):
    request_id: str
    project_id: str
    release_id: str
    sa_id: str
    sa_name: str
    target_refs: list[str]
    metric_name: str
    definition: str
    formula: str
    required_filters: list[str]
    selected_dimensions: list[str]
    selected_segments: list[str]
    upstream_formulas: dict[str, str]
    dialect: str
    sql_sha256: str
    sha256: str
    created_at: datetime
    expires_at: int


class BusinessRequests(BaseModel):
    items: list[BusinessRequest]


def _hash(value):
    return digest(
        json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
        )
    )


def _seal(meta):
    return _hash({k: v for k, v in meta.items() if k not in _MUTABLE})


def _authorization(db, plan, sa):
    user = db.get(IamUser, plan.user_id)
    member = db.get(ProjectMember, (plan.project_id, plan.user_id))
    roles = {user.role_id}
    if member:
        roles.add(member.role_id)
    # Both SA timestamps last_used_at and updated_at change on every MCP call.
    return _hash(
        [
            plan.user_id,
            plan.project_id,
            plan.release_id,
            plan.mcp_session,
            user.updated_at.isoformat(),
            member.updated_at.isoformat() if member else None,
            [(rid, db.get(IamRole, rid).version) for rid in sorted(roles)],
            sa.sa_id,
            sa.scope,
            sa.required_permissions_json,
            _as_utc(sa.expires_at).isoformat(),
        ]
    )


def _source(db, ctx, plan, *, now=None):
    # choices.assess records direct matches before top_k. Never count the SQL dependency closure.
    decision = ctx.decision or {}
    targets = [ref for ref in plan.selected_refs if ref.startswith("metric:")]
    if (
        not isinstance(ctx, McpSession)
        or not ctx.initialized
        or ctx.backend != "postgresql"
        or ctx.session_hash != plan.mcp_session
        or plan.slot != digest("mcp:" + ctx.session_hash)
        or not ctx.searched_release
        or ctx.searched_release != plan.release_id
        or ctx.active_clarification
        or not decision.get("turn_id")
        or decision.get("can_generate_sql") is not True
        or any(decision.get(k) for k in ("options", "gap_id", "blocked"))
        or decision.get("selected_refs") != plan.selected_refs
        or len(targets) != 1
        or targets[0] not in ctx.evidence
        or any(
            not ref.startswith(("metric:", "binding:", "segment:")) for ref in plan.selected_refs
        )
    ):
        raise plans.stale()
    plans.require_active(db, plan, now=now)
    sa = db.get(McpServiceAccount, ctx.sa_id)
    if sa.scope != "knowledge_and_query":
        raise plans.stale()
    return dict(
        sa_id=sa.sa_id,
        turn_id=decision["turn_id"],
        target_refs=targets,
        selected_refs=plan.selected_refs,
        authorization_digest=_authorization(db, plan, sa),
        rollback=cli_plans.rollback_marker(db, plan.project_id),
    )


def _live_grain_evidence(manifest, ref):
    """Collect live published grain sources (datasets/tables/join_proofs) and D2 declarations."""
    evidence = manifest.get("evidence", {})
    graph = {n["id"]: n.get("payload", {}) for n in manifest.get("graph", [])}
    seen, datasets, joins = set(), {}, {}
    todo = [ref]
    while todo:
        cur = todo.pop()
        if cur in seen or cur not in evidence:
            continue
        seen.add(cur)
        item = evidence[cur]
        payload = item.get("payload", {})
        if cur.startswith("dataset:"):
            table_ref = payload.get("table_ref")
            table = graph.get(f"table:{table_ref}", {}) if table_ref else {}
            datasets[cur] = dict(
                table_ref=table_ref,
                grain=payload.get("grain", []),
                grain_candidates=table.get("grain_candidates", []),
                partition_columns=table.get("partition_columns", []),
            )
        elif cur.startswith("join:"):
            joins[cur] = manifest.get("join_proofs", {}).get(cur)
        todo.extend(payload.get("depends_on_metrics", []))
        todo.extend(payload.get("expression_dependencies", []))
        todo.extend(
            src
            for src in item.get("sources", [])
            if src.startswith(("metric:", "dataset:", "join:"))
        )
    return dict(
        declarations=manifest.get("grain_proofs", []),
        datasets=datasets,
        join_proofs=joins,
    )


def _proofs(manifest, ref):
    return dict(
        mapping_commit=manifest["c_commit"],
        batch_id=manifest["b_version"],
        definition_digest=_hash(manifest["evidence"][ref]["payload"]),
        grain_proof_digest=_hash(_live_grain_evidence(manifest, ref)),
    )


def verify_proofs(meta, manifest):
    ref = meta["target_refs"][0]
    if ref not in manifest["evidence"] or any(
        meta.get(k) != v for k, v in _proofs(manifest, ref).items()
    ):
        raise plans.stale()


def business_purpose_candidate(db, context, plan, release, result, sql, refs):
    """Called only after validate has proved the full output and required predicates."""
    ctx = db.get(McpSession, plan.mcp_session)
    if not ctx or ctx.revision != context.revision or not result["valid"] or plan.validation:
        return None
    try:
        source = _source(db, ctx, plan)
    except AppError:
        return None
    now = _utc_now()
    normalized = result["normalized_sql"]
    meta = dict(
        kind=KIND,
        schema_version=1,
        business_request_id=uuid4().hex,
        **source,
        input_digest=digest(sql),
        sql=normalized,
        sql_sha256=digest(normalized),
        dialect=result["dialect"],
        manifest_digest=release.manifest_digest,
        dependency_digest=result["dependency_digest"],
        refs=refs,
        **_proofs(release.manifest, source["target_refs"][0]),
        created_at=now.isoformat(),
        expires_at=int(now.timestamp()) + 900,
        status="pending",
        confirmed_at=None,
        login_id=None,
        version=None,
    )
    return dict(meta, purpose_sha256=_seal(meta))


def _check(db, ctx, plan, *, now=None):
    m = plan.cli_request
    if (
        m.get("kind") != KIND
        or m.get("schema_version") != 1
        or "physical" in m
        or "request_id" in m
        or m.get("purpose_sha256") != _seal(m)
        or m["expires_at"] <= (now or _utc_now()).timestamp()
        or digest(m["sql"]) != m["sql_sha256"]
        or any(m.get(k) != value for k, value in _source(db, ctx, plan, now=now).items())
        or m["manifest_digest"]
        != db.scalar(
            select(Build.published_digest).where(
                Build.project_id == plan.project_id,
                Build.release_id == plan.release_id,
                Build.stage == "published",
            )
        )
    ):
        raise plans.stale()


def confirmed_origin(db, ctx, plan, *, now=None):
    m = plan.cli_request
    if m.get("status") != "purpose_confirmed" or not m.get("login_id") or not m.get("confirmed_at"):
        return None
    _check(db, ctx, plan, now=now)
    cli_plans.require_login(db, m["login_id"], plan.user_id, now=now)
    v = plan.validation
    if v and (
        v["version"] != m["version"]
        or v["sql"] != m["sql"]
        or v["sha256"] != m["sql_sha256"]
        or v["dialect"] != m["dialect"]
        or v["expires_at"] > m["expires_at"]
        or v["manifest"] != m["manifest_digest"]
        or v["dependency_digest"] != m["dependency_digest"]
    ):
        raise plans.stale()
    return [KIND, m["purpose_sha256"], m["login_id"], m["confirmed_at"]]


def pending(uid, pid):
    p = plans.QueryPlan
    return cli_plans.owner_slots(uid, pid).where(
        p.validation.is_(None), p.cli_request["kind"].as_string() == KIND
    )


def check_pending(db, plan, *, now=None):
    m = plan.cli_request
    if (
        plan.validation is not None
        or not m
        or m.get("status") != "pending"
        or any(
            m.get(k) is not None
            for k in ("confirmed_at", "login_id", "version", "approval", "credential")
        )
    ):
        raise plans.stale()
    ctx = db.get(McpSession, plan.mcp_session)
    if not ctx:
        raise plans.stale()
    _check(db, ctx, plan, now=now)


def verify_pending(plan, manifest):
    m = plan.cli_request
    verify_proofs(m, manifest)
    result, _ = plans.validate(manifest, m["sql"], m["dialect"], set(plan.selected_refs))
    if (
        not result["valid"]
        or result["normalized_sql"] != m["sql"]
        or result["dependency_digest"] != m["dependency_digest"]
    ):
        raise plans.stale()


def _meaning(manifest, plan):
    # Use the validated mapping and both dependency edges followed by Review.formula.
    m = plan.cli_request
    mapping = Mapping(manifest, set(plan.selected_refs), m["dialect"])
    target = m["target_refs"][0]
    todo = [target]
    formulas = {}
    filters = []
    while todo:
        ref = todo.pop()
        if ref in formulas:
            continue
        data = mapping.metric(ref)
        expr = data["expression"]
        formulas[ref] = next(
            (
                item["expression"]
                for item in expr.get("nonportable_dialects", [])
                if item["dialect"].lower() == mapping.dialect
            ),
            expr["sql"],
        )
        filters.extend(data.get("required_filters", []))
        todo.extend(data.get("depends_on_metrics", []))
        todo.extend(data.get("expression_dependencies", []))
    dimensions, segments = [], []
    for ref in plan.selected_refs:
        if ref == target:
            continue
        data = mapping.payload(ref)
        if ref.startswith("segment:"):
            segments.append(data.get("display_name") or ref)
        else:
            dimensions.append(data.get("display_name") or data.get("role_alias") or ref)
        if predicate := data.get("filter_predicate"):
            filters.append(predicate)
    return dict(
        formula=formulas.pop(target),
        upstream_formulas=formulas,
        required_filters=list(dict.fromkeys(filters)),
        selected_dimensions=dimensions,
        selected_segments=segments,
    )


def listing(db, settings, uid, pid):
    items = []
    manifest = None
    for plan in db.scalars(pending(uid, pid)):
        try:
            check_pending(db, plan)
            if manifest is None:
                manifest = plans.submission_scope(db, settings, plan)
            verify_pending(plan, manifest)
        except AppError:
            continue
        m = plan.cli_request
        evidence = manifest["evidence"]
        ref = m["target_refs"][0]
        payload = evidence[ref]["payload"]
        items.append(
            BusinessRequest(
                request_id=m["business_request_id"],
                project_id=pid,
                release_id=plan.release_id,
                sa_id=m["sa_id"],
                sa_name=db.get(McpServiceAccount, m["sa_id"]).name_suffix,
                target_refs=[ref],
                metric_name=payload.get("display_name") or payload["name"],
                definition=payload.get("description") or "",
                **_meaning(manifest, plan),
                dialect=m["dialect"],
                sql_sha256=m["sql_sha256"],
                sha256=m["purpose_sha256"],
                created_at=m["created_at"],
                expires_at=m["expires_at"],
            )
        )
    return BusinessRequests(items=items)


def resolve(request, actor, pid, request_id, payload, *, confirm):
    state = request.app.state
    factory = create_session_factory(state.engine)
    with factory() as db:
        query = pending(actor.user.user_id, pid).where(
            plans.QueryPlan.cli_request["business_request_id"].as_string() == request_id
        )
        matches = list(db.scalars(query.limit(2)))
        if len(matches) != 1:
            raise plans.stale()
        plan = matches[0]
        check_pending(db, plan)
        m = plan.cli_request
        if payload.sha256 != m["purpose_sha256"]:
            raise plans.stale()
        db.expunge(plan)
    if confirm:
        plan.cli_request = dict(
            m,
            status="purpose_confirmed",
            login_id=actor.session_id,
            confirmed_at=_utc_now().isoformat(),
        )
        plans.evaluate(state, plan, m["sql"], m["dialect"])
        if not plan.validation:
            raise plans.stale()
        plan.validation["expires_at"] = min(plan.validation["expires_at"], m["expires_at"])
    response = None
    with factory.begin() as db:
        live = cli_plans.lock_owner(db, actor, plan)
        check_pending(db, live)
        if live.cli_request != m:
            raise plans.stale()
        if confirm:
            live.validation = plan.validation
            live.cli_request = dict(plan.cli_request, version=live.validation["version"])
            sa = cli_plans.eligible(db, live)
            plans.verify_submission(db, state.settings, live)
            response = cli_plans._view(live, sa)
        else:
            live.cli_request = None
        action = "cli_business_purpose_confirm" if confirm else "cli_business_purpose_cancel"
        cli_plans.audit_decision(db, request, live, m["sa_id"], action, request_id)
    return response
