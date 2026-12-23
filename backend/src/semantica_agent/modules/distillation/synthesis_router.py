"""S16 project-scoped inspection of a frozen evidence ledger."""

from contextlib import contextmanager
from typing import Literal

from fastapi import APIRouter, Query, Request, Response
from pydantic import BaseModel
from sqlalchemy import func, select

from semantica_agent.core.envelope import ApiEnvelope, PaginatedData, make_envelope
from semantica_agent.core.errors import AppError
from semantica_agent.core.request_context import get_request_id, get_trace_id, resolve_project_scope
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.iam.authz import require_permission

from .evidence_ledger import Evidence, Run, coverage
from .evidence_sources import reauthorize
from .metric_impact import CoverageImpact, decide_impact
from .router import _require_actor
from .synthesis_control import (
    SynthesisCommand,
    SynthesisControlResult,
    actions,
    control,
    visible_phase,
)

router = APIRouter(tags=["distillation"])
ROOT = "/api/v1/distillation/{project_id}/synthesis-runs/{synthesis_run_id}"


@router.post(ROOT + "/metric-impact")
def confirm_coverage_impact(
    request: Request,
    response: Response,
    project_id: str,
    synthesis_run_id: str,
    payload: CoverageImpact,
) -> ApiEnvelope[str]:
    state = request.app.state
    key = decide_impact(
        state.engine,
        project_id,
        synthesis_run_id,
        _actor(request, project_id),
        payload,
        get_request_id(request),
        settings=state.settings,
    )
    return _reply(request, response, key)


def _version_changed():
    return AppError(
        status_code=409,
        code="SYNTHESIS_VERSION_CHANGED",
        message="执行版本已更新，请重新核对统计",
    )


def _actor(request, project_id):
    actor = _require_actor(request)
    resolve_project_scope(request, project_id)
    if any(value != project_id for value in request.query_params.getlist("project_id")):
        raise AppError(status_code=400, code="PROJECT_CONTEXT_CONFLICT", message="项目上下文不一致")
    for permission in ("distill:manage", "knowledge:assets", "ask:chat"):
        require_permission(actor, permission, project_id=project_id)
    return actor


@contextmanager
def _read_run(request, project_id, run_id):
    actor = _actor(request, project_id)
    with create_session_factory(request.app.state.engine).begin() as db:
        from .synthesis_locks import lock_run

        run = lock_run(db, run_id, pid=project_id, read=True)
        if not run or run.frozen.get("project_id") != project_id:
            raise AppError(status_code=404, code="SYNTHESIS_RUN_NOT_FOUND", message="未找到该执行")
        reauthorize(
            db, settings=request.app.state.settings, user_id=actor.user.user_id, frozen=run.frozen
        )
        from .synthesis_records import verify_run_origin

        verify_run_origin(db, run, actor.user.user_id)
        yield db, run
        # SQLite ignores FOR SHARE. Check the version again after scanning the ledger.
        if db.scalar(select(Run.version).where(Run.run_id == run_id)) != run.version:
            raise _version_changed()
        reauthorize(
            db, settings=request.app.state.settings, user_id=actor.user.user_id, frozen=run.frozen
        )


class SynthesisCoverage(BaseModel):
    recovery: str | None = None
    raw_mentions: int
    unique_sources: int
    unique_rules: int
    excluded: int
    denominator: int
    verified: int
    merged: int
    verification_rate: float | None
    merge_rate: float | None
    by_status: dict[str, int]
    required_statements: int
    routed_statements: int
    destinations: dict[str, int]
    blocked: bool


class SynthesisUsage(BaseModel):
    input_limit: int = 0
    output_limit: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    requests: int = 0
    batches: int = 0
    unknown: int = 0


class SynthesisRunDetail(BaseModel):
    unconfirmed_request_ids: list[str]
    uncertain_batches: int
    usage: SynthesisUsage
    synthesis_run_id: str
    task_id: str
    project_id: str
    source: str
    target: str
    version: int
    release_id: str
    backend: str
    manifest_digest: str
    phase: str
    coverage: SynthesisCoverage
    available_actions: list[str]
    proposal_id: str | None
    revision: int | None
    previous_id: str | None
    blocker: str | None


def _reply(request, response, data):
    response.headers["Cache-Control"] = "no-store"
    return make_envelope(
        code="OK",
        message="success",
        request_id=get_request_id(request),
        trace_id=get_trace_id(request),
        data=data,
    )


@router.get(ROOT)
def get_synthesis_run_detail(
    request: Request, response: Response, project_id: str, synthesis_run_id: str
) -> ApiEnvelope[SynthesisRunDetail]:
    with _read_run(request, project_id, synthesis_run_id) as (db, run):
        return _reply(request, response, run_detail(db, run))


def run_detail(db, run):
    from .budget_ledger import _Scope
    from .synthesis_records import uncertain_summary

    scope = db.get(_Scope, (run.project_id, run.task_id, run.run_id, ""))
    uncertain, unconfirmed_ids = uncertain_summary(db, run)
    phase = visible_phase(db, run)
    from .budget_ledger import _CONCEPT

    usage = SynthesisUsage.model_validate(scope.usage if scope else run.usage)
    usage.input_limit = scope.limits["input_tokens"] if scope else _CONCEPT.input_tokens
    usage.output_limit = scope.limits["output_tokens"] if scope else _CONCEPT.output_tokens
    stats = coverage(db, run.run_id)
    return SynthesisRunDetail(
        usage=usage,
        uncertain_batches=uncertain,
        unconfirmed_request_ids=unconfirmed_ids,
        synthesis_run_id=run.run_id,
        task_id=run.task_id,
        project_id=run.project_id,
        source=run.source,
        target=run.target,
        version=run.version,
        release_id=run.frozen["release_id"],
        backend=run.frozen["backend"],
        manifest_digest=run.frozen["manifest_digest"],
        phase=phase,
        coverage=stats,
        available_actions=actions(phase),
        proposal_id=run.proposal_id,
        revision=run.revision,
        previous_id=run.previous_id,
        blocker=stats["recovery"] or run.blocker,
    )


EvidenceStatus = Literal[
    "PENDING", "EXTRACTED", "VERIFIED", "MERGED", "CONFLICTED", "EXCLUDED", "FAILED"
]


class SynthesisAnchor(BaseModel):
    doc_id: str
    version_id: str
    parser_version: str
    section_id: str
    start_line: int
    end_line: int
    start_offset: int | None
    end_offset: int | None


class SynthesisAlternative(BaseModel):
    ref: str
    path: str
    definition: str


class SynthesisRuleLink(BaseModel):
    fingerprint: str
    status: EvidenceStatus
    reason: str
    destination: str | None = None
    target_ref: str | None = None
    paragraph: str | None = None
    proposal_id: str | None = None
    alternatives: list[SynthesisAlternative] = []
    conflict_quote: str | None = None
    scope: str | None = None
    effective_from: str | None = None
    effective_to: str | None = None


class SynthesisEvidenceItem(BaseModel):
    fingerprint: str
    anchor: SynthesisAnchor
    status: EvidenceStatus
    required: bool
    reason: str
    mention_count: int
    rules: list[SynthesisRuleLink]


class SynthesisEvidencePage(PaginatedData[SynthesisEvidenceItem]):
    version: int
    runs: list[SynthesisRunDetail] = []


def _run_restricted(db, run_ids) -> set[str]:
    from .semantic_verify import (
        BatchSemanticExtractV2,
        _batch_restricted,
        collect_restricted_from_links,
    )
    from .synthesis_records import (
        BatchRecord,
        eligible_ancestor_run_ids,
        extract_attempt_restricted_identifiers,
    )

    restricted: set[str] = set()
    if not run_ids:
        return restricted
    all_run_ids: set[str] = set()
    for run in db.scalars(select(Run).where(Run.run_id.in_(run_ids))):
        all_run_ids.update(eligible_ancestor_run_ids(db, run))
    if not all_run_ids:
        all_run_ids = set(run_ids)
    for rules in db.scalars(select(Evidence.rules).where(Evidence.run_id.in_(all_run_ids))):
        restricted.update(collect_restricted_from_links(rules))
    for rec in db.scalars(
        select(BatchRecord).where(
            BatchRecord.run_id.in_(all_run_ids),
            BatchRecord.stage.in_(("extract", "repair")),
        )
    ):
        restricted.update(extract_attempt_restricted_identifiers(rec.attempts, strict=False))
        if rec.state == "verified" and isinstance(rec.result, dict) and rec.result:
            try:
                parsed = BatchSemanticExtractV2.model_validate(rec.result)
                restricted.update(_batch_restricted(parsed, source_texts=None, require_quote=False))
            except (TypeError, ValueError):
                pass
    return restricted


def _safe_conflict_quote(rule, restricted) -> str | None:
    from semantica_agent.semantic_audit.grounding import validate_public_content

    assertion = rule.get("assertion")
    if not assertion:
        return None
    if validate_public_content(assertion, restricted_identifiers=restricted):
        return (
            "公式口径存在业务分歧，请回读原文核对"
            if rule.get("statement_type") == "formula"
            else "口径存在业务分歧，请回读原文核对"
        )
    return assertion


def _item(row, project_id, *, restricted=None):
    from .semantic_verify import collect_restricted_from_links

    if row.anchor.get("project_id") != project_id:
        raise AppError(status_code=409, code="A_EVIDENCE_STALE", message="请重新核对来源")
    has_conflict = row.status == "CONFLICTED" and any(
        link["status"] == "CONFLICTED" for link in row.rules
    )
    all_restricted = (
        (set(restricted) if restricted is not None else collect_restricted_from_links(row.rules))
        if has_conflict
        else ()
    )
    links = []
    for link in row.rules:
        rule = link["rule"]
        conflict = link["status"] == "CONFLICTED" and row.status == "CONFLICTED"
        links.append(
            SynthesisRuleLink.model_validate(
                dict(
                    link,
                    conflict_quote=_safe_conflict_quote(rule, all_restricted) if conflict else None,
                    scope=rule.get("applicable_scope"),
                    effective_from=rule.get("effective_from"),
                    effective_to=rule.get("effective_to"),
                )
            )
        )
    return SynthesisEvidenceItem(
        fingerprint=row.fingerprint,
        anchor=row.anchor,
        status=row.status,
        required=row.required,
        reason=row.reason,
        mention_count=len(row.mentions),
        rules=links,
    )


@router.get("/api/v1/distillation/{project_id}/synthesis-reviews/{proposal_id}")
def review_statements(
    request: Request,
    response: Response,
    project_id: str,
    proposal_id: str,
    expected_revision: int = Query(ge=1),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
) -> ApiEnvelope[SynthesisEvidencePage]:
    from .models import DistillationProposal
    from .synthesis_preview import current_runs

    actor = _actor(request, project_id)
    with create_session_factory(request.app.state.engine).begin() as db:
        from .synthesis_locks import lock_scope, prepare

        prepare(db, project_id, {proposal_id})
        lock_scope(db, project_id, {proposal_id}, read=True)
        proposal = db.scalar(
            select(DistillationProposal)
            .filter_by(project_id=project_id, proposal_id=proposal_id)
            .execution_options(populate_existing=True)
        )
        if (
            not proposal
            or proposal.current_revision != expected_revision
            or proposal.source == "manual"
        ):
            raise _version_changed()
        runs = current_runs(db, proposal, lock=False)
        if not runs and proposal.source != "migration":
            return _reply(
                request,
                response,
                SynthesisEvidencePage(
                    version=expected_revision,
                    items=[],
                    page=page,
                    page_size=page_size,
                    total=0,
                    total_pages=0,
                ),
            )
        if not runs or any(
            r.source != proposal.source
            or r.revision != expected_revision
            or r.frozen != runs[0].frozen
            or r.frozen.get("project_id") != project_id
            for r in runs
        ):
            raise _version_changed()
        reauthorize(
            db,
            settings=request.app.state.settings,
            user_id=actor.user.user_id,
            frozen=runs[0].frozen,
        )
        if proposal.source != "migration":
            from .regeneration_sources import verify_link

            verify_link(
                db,
                proposal,
                runs[0].frozen,
                actor.user.user_id,
                refreshed=bool(runs[0].previous_id),
            )
        # Identical reruns keep their audit trail. Show one copy per target.
        unique = {r.target: r.run_id for r in sorted(runs, key=lambda r: r.created_at)}
        query = select(Evidence).where(Evidence.run_id.in_(unique.values()))
        total = db.scalar(select(func.count()).select_from(query.subquery()))
        rows = db.scalars(
            query.order_by(Evidence.run_id, Evidence.fingerprint)
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        entries = list(rows)
        page_ids = {row.run_id for row in entries}
        restricted = (
            _run_restricted(db, page_ids)
            if any(row.status == "CONFLICTED" for row in entries)
            else ()
        )
        result = SynthesisEvidencePage(
            version=expected_revision,
            runs=[run_detail(db, r) for r in runs if r.run_id in page_ids or not total],
            items=[_item(row, project_id, restricted=restricted) for row in entries],
            page=page,
            page_size=page_size,
            total=total,
            total_pages=(total + page_size - 1) // page_size,
        )
        return _reply(request, response, result)


@router.get(ROOT + "/evidence")
def list_synthesis_evidence(
    request: Request,
    response: Response,
    project_id: str,
    synthesis_run_id: str,
    status: EvidenceStatus | None = None,
    page: int = Query(1, ge=1, le=1000000),
    page_size: int = Query(20, ge=1, le=100),
    expected_version: int | None = Query(None, ge=1),
) -> ApiEnvelope[SynthesisEvidencePage]:
    with _read_run(request, project_id, synthesis_run_id) as (db, run):
        if expected_version is not None and run.version != expected_version:
            raise _version_changed()
        filters = [Evidence.run_id == run.run_id]
        if status:
            filters.append(Evidence.status == status)
        total = db.scalar(select(func.count()).select_from(Evidence).where(*filters))
        rows = db.scalars(
            select(Evidence)
            .where(*filters)
            .order_by(Evidence.fingerprint)
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        entries = list(rows)
        restricted = (
            _run_restricted(db, {run.run_id})
            if any(row.status == "CONFLICTED" for row in entries)
            else ()
        )
        items = [_item(row, project_id, restricted=restricted) for row in entries]
        data = SynthesisEvidencePage(
            version=run.version,
            items=items,
            page=page,
            page_size=page_size,
            total=total,
            total_pages=(total + page_size - 1) // page_size,
        )
        return _reply(request, response, data)


def _control(request, response, project_id, run_id, action, body):
    actor = _actor(request, project_id)
    result = control(
        request.app.state.engine,
        request.app.state.settings,
        project_id=project_id,
        run_id=run_id,
        user_id=actor.user.user_id,
        action=action,
        body=body,
    )
    return _reply(request, response, result)


@router.post(ROOT + "/pause")
def pause_synthesis_run(
    request: Request,
    response: Response,
    project_id: str,
    synthesis_run_id: str,
    body: SynthesisCommand,
) -> ApiEnvelope[SynthesisControlResult]:
    return _control(request, response, project_id, synthesis_run_id, "pause", body)


@router.post(ROOT + "/resume")
def resume_synthesis_run(
    request: Request,
    response: Response,
    project_id: str,
    synthesis_run_id: str,
    body: SynthesisCommand,
) -> ApiEnvelope[SynthesisControlResult]:
    return _control(request, response, project_id, synthesis_run_id, "resume", body)


@router.post(ROOT + "/reanalyze")
def reanalyze_synthesis_run(
    request: Request,
    response: Response,
    project_id: str,
    synthesis_run_id: str,
    body: SynthesisCommand,
) -> ApiEnvelope[SynthesisControlResult]:
    return _control(request, response, project_id, synthesis_run_id, "reanalyze", body)


@router.post(ROOT + "/cancel")
def cancel_synthesis_run(
    request: Request,
    response: Response,
    project_id: str,
    synthesis_run_id: str,
    body: SynthesisCommand,
) -> ApiEnvelope[SynthesisControlResult]:
    return _control(request, response, project_id, synthesis_run_id, "cancel", body)
