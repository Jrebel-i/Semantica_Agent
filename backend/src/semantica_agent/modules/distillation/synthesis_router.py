"""S16 project-scoped inspection of a frozen evidence ledger."""

import re
from contextlib import contextmanager
from typing import Literal

from fastapi import APIRouter, Query, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import select, tuple_

from semantica_agent.core.envelope import ApiEnvelope, PaginatedData
from semantica_agent.core.errors import AppError
from semantica_agent.core.request_context import (
    reply,
    resolve_project_scope,
)
from semantica_agent.db.engine import create_session_factory, scalar_page
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.dependencies import require_actor

from .evidence_ledger import Evidence, Run, coverage
from .evidence_sources import reauthorize
from .migration_readability import (
    AssetProjection,
    MigrationVerificationSummary,
    SynthesisFilterFactView,
    SynthesisMappingLink,
    SynthesisTopicLink,
    enrich_rule_link,
    review_assets,
    run_verification_summary,
    verification_summaries,
)
from .public_projection import _restricted
from .synthesis_control import (
    MigrationReviewCommand,
    SynthesisCommand,
    SynthesisControlResult,
    actions,
    control,
    visible_phase,
)
from .synthesis_review import (
    BlockerKind,
    MigrationReviewRecord,
    ReviewKind,
    migration_outcome,
    migration_review_kind,
    proposal_outcomes,
    review_history,
)
from .target_triage import is_safe_public_label

router = APIRouter(tags=["distillation"])
ROOT = "/api/v1/distillation/{project_id}/synthesis-runs/{synthesis_run_id}"


def _version_changed():
    return AppError.conflict("SYNTHESIS_VERSION_CHANGED", "执行版本已更新，请重新核对统计")


def _actor(request, project_id):
    actor = require_actor(request)
    resolve_project_scope(request, project_id)
    if any(value != project_id for value in request.query_params.getlist("project_id")):
        raise AppError(status_code=400, code="PROJECT_CONTEXT_CONFLICT", message="项目上下文不一致")
    for permission in ("distill:manage", "knowledge:assets", "ask:chat"):
        require_permission(actor, permission, project_id=project_id)
    return actor


@contextmanager
def _read_run(request, project_id, run_id, *, metadata_only=False):
    actor = _actor(request, project_id)
    with create_session_factory(request.app.state.engine).begin() as db:
        from .synthesis_locks import lock_run

        run = lock_run(db, run_id, pid=project_id, read=True)
        if not run or run.frozen.get("project_id") != project_id:
            raise AppError.not_found("SYNTHESIS_RUN_NOT_FOUND", "未找到该执行")

        def check_baseline():
            return reauthorize(
                db,
                settings=request.app.state.settings,
                user_id=actor.user.user_id,
                frozen=run.frozen,
                metadata_only=metadata_only and run.source == "migration",
            )

        stale = check_baseline()
        from .synthesis_records import verify_run_origin

        verify_run_origin(db, run, actor.user.user_id)
        yield db, run, stale
        # SQLite ignores FOR SHARE. Check the version again after scanning the ledger.
        if db.scalar(select(Run.version).where(Run.run_id == run_id)) != run.version:
            raise _version_changed()
        if check_baseline() != stale:
            raise _version_changed()


class SynthesisCoverage(BaseModel):
    recovery: str | None = None
    raw_mentions: int
    unique_sources: int
    unique_rules: int
    excluded: int
    denominator: int
    verified: int
    merged: int
    quarantined_count: int = 0
    quarantined_statements: int = 0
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
    verification_receipt: MigrationVerificationSummary | None = None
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
    blocker_kind: BlockerKind | None
    blocker_code: str | None
    blocker_details: dict | None
    baseline_stale: bool
    outcome: str | None = None
    review_kind: ReviewKind | None = None
    review_history: list[MigrationReviewRecord] = Field(default_factory=list)


def _reply(request, response, data):
    response.headers["Cache-Control"] = "no-store"
    return reply(request, data)


@router.get(ROOT)
def get_synthesis_run_detail(
    request: Request, response: Response, project_id: str, synthesis_run_id: str
) -> ApiEnvelope[SynthesisRunDetail]:
    with _read_run(request, project_id, synthesis_run_id, metadata_only=True) as (db, run, stale):
        return _reply(
            request,
            response,
            run_detail(db, run, baseline_stale=stale, settings=request.app.state.settings),
        )


def _planning_run_ids(db, run) -> set[str]:
    ids = {run.run_id}
    if run.proposal_id:
        from .models import DistillationProposal
        from .synthesis_preview import current_runs

        proposal = db.scalar(
            select(DistillationProposal).filter_by(
                project_id=run.project_id, proposal_id=run.proposal_id
            )
        )
        if proposal:
            ids.update(r.run_id for r in current_runs(db, proposal, lock=False))
        ids.update(
            db.scalars(
                select(Run.run_id).filter_by(
                    project_id=run.project_id,
                    proposal_id=run.proposal_id,
                    revision=run.revision,
                )
            )
        )
    if run.source == "migration" and run.task_id:
        ids.update(
            db.scalars(
                select(Run.run_id).filter_by(
                    project_id=run.project_id,
                    task_id=run.task_id,
                    source="migration",
                )
            )
        )
    return ids


def _public_target(db, run, *, restricted=None):
    from semantica_agent.semantic_audit.grounding import validate_public_content

    if restricted is _RESTRICTED_UNAVAILABLE:
        return "待核实业务名称"
    if restricted is None:
        try:
            restricted = _run_restricted(db, _planning_run_ids(db, run))
        except (AppError, ValueError, TypeError, KeyError):
            return "待核实业务名称"
    rows = db.scalars(
        select(Evidence.rules)
        .filter_by(run_id=run.run_id)
        .order_by(Evidence.fingerprint)
        .execution_options(yield_per=128)
    )
    for links in rows:
        for link in links:
            rule = link["rule"]
            label = rule.get("display_label")
            if (
                link["status"] in ("VERIFIED", "MERGED", "CONFLICTED")
                and rule["target"] == run.target
                and label
                and label.strip()
                and not _restricted(label, restricted)
                and is_safe_public_label(run.target, label, restricted=restricted)
            ):
                return label
    if _restricted(run.target, restricted) or validate_public_content(
        run.target, restricted_identifiers=restricted
    ):
        return "待核实业务名称"
    return run.target


def run_detail(
    db,
    run,
    *,
    restricted=None,
    proposals=None,
    histories=None,
    baseline_stale=False,
    settings=None,
    receipts=None,
):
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
    if proposals is None:
        proposals = proposal_outcomes(
            db, run.project_id, {run.proposal_id} if run.proposal_id else set()
        )
    if histories is None:
        histories = review_history(db, [run])
    review_kind = migration_review_kind(run)
    outcome = "pausing" if phase == "pausing" else migration_outcome(run, proposals)
    if outcome == "merged" and not run.proposal_id and set(stats["destinations"]) == {"reuse"}:
        outcome = "reused"
    receipt = (
        receipts.get(run.run_id)
        if receipts is not None
        else run_verification_summary(db, run, settings=settings)
    )
    if baseline_stale and receipt is not None:
        receipt = receipt.model_copy(
            update={
                "auto_approval_eligible": False,
                "auto_approval_blockers": list(
                    dict.fromkeys([*receipt.auto_approval_blockers, "基准快照已过期"])
                ),
            }
        )
    return SynthesisRunDetail(
        verification_receipt=receipt,
        outcome=outcome,
        usage=usage,
        uncertain_batches=uncertain,
        unconfirmed_request_ids=unconfirmed_ids,
        synthesis_run_id=run.run_id,
        task_id=run.task_id,
        project_id=run.project_id,
        source=run.source,
        target=_public_target(db, run, restricted=restricted),
        version=run.version,
        release_id=run.frozen["release_id"],
        backend=run.frozen["backend"],
        manifest_digest=run.frozen["manifest_digest"],
        phase=phase,
        coverage=stats,
        available_actions=actions(phase, review_kind=review_kind, baseline_stale=baseline_stale),
        baseline_stale=baseline_stale,
        blocker_kind=run.blocker_kind,
        blocker_code=run.blocker_code,
        blocker_details=run.blocker_details,
        review_kind=review_kind,
        review_history=histories.get(run.run_id, []),
        proposal_id=run.proposal_id,
        revision=run.revision,
        previous_id=run.previous_id,
        blocker=run.blocker or stats["recovery"],
    )


EvidenceStatus = Literal[
    "PENDING", "EXTRACTED", "VERIFIED", "MERGED", "QUARANTINED", "CONFLICTED", "EXCLUDED", "FAILED"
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
    target_display_name: str | None = None
    mapping_status: (
        Literal[
            "bound", "reused", "not_required", "missing_evidence", "candidate_pending", "unknown"
        ]
        | None
    ) = None
    mapping_details: list[SynthesisMappingLink] = Field(default_factory=list)
    topic_details: SynthesisTopicLink | None = None
    filter_facts: list[SynthesisFilterFactView] = Field(default_factory=list)
    fingerprint: str
    status: EvidenceStatus
    reason: str
    display_name: str | None = None
    mapping_refs: list[str] = Field(default_factory=list)
    topic_owners: list[str] = Field(default_factory=list)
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


def _formula_restrictions(formula, *, source_text):
    from .business_formula import _arithmetic
    from .formula_syntax import split_top_level_assignment
    from .semantic_verify import _physical_formula_identifiers

    # The SQL parser also accepts simple business equations as column arithmetic.
    # Only exclude plain symbols in that grammar. Qualified, quoted and snake_case
    # identifiers, calls, catalog columns and physical receipts remain restricted.
    if formula:
        _, rhs = split_top_level_assignment(formula)
        if _arithmetic(rhs):
            # Decimal points are not qualification, and grouping is not a call.
            plain = re.sub(r"\$\{([A-Za-z][A-Za-z0-9]*)\}", r"\1", rhs)
            if re.fullmatch(r"[A-Za-z0-9\s()+*/%^.-]+", plain) and not re.search(
                r"[A-Za-z]\w*\s*\(|[A-Za-z]\.|\.[A-Za-z]", plain
            ):
                return set()
            formula = re.sub(r"\$\{[A-Za-z][A-Za-z0-9]*\}", "0", formula)
    return _physical_formula_identifiers(formula, source_text=source_text)


def _run_restricted(db, run_ids, *, catalog=None) -> set[str]:
    from .evidence_identity import parse_statement
    from .field_label_evidence import declared_identifiers
    from .public_projection import (
        InferredDimension,
        inline_physical_identifiers,
        physical_restrictions,
    )
    from .semantic_verify import (
        BatchSemanticExtractV2,
        _physical_formula_identifiers,
        collect_restricted_from_links,
    )
    from .sql_variant_admission import PinnedZoneBCatalog
    from .synthesis_records import (
        BatchRecord,
        digest,
        extract_attempt_restricted_identifiers,
    )

    restricted: set[str] = set()
    if not run_ids:
        return restricted
    all_run_ids: set[str] = set()
    pins = set()
    snapshots = []
    referenced_tables = set()
    inferred = set()
    catalog_names = set()
    pending = set(run_ids)
    while pending:
        batch_runs = list(db.scalars(select(Run).where(Run.run_id.in_(pending))))
        pending.clear()
        new_tasks = set()
        for run in batch_runs:
            # A successful retry acquires a proposal that its blocked parent never had.
            ancestor = run
            while ancestor and ancestor.run_id not in all_run_ids:
                if (
                    ancestor.project_id != run.project_id
                    or ancestor.source != run.source
                    or ancestor.target != run.target
                    or ancestor.frozen != run.frozen
                ):
                    break
                all_run_ids.add(ancestor.run_id)
                if ancestor.source == "migration":
                    new_tasks.add((ancestor.project_id, ancestor.task_id))
                pin = ancestor.frozen.get("b_snapshot_ref")
                if pin and ancestor.frozen.get("project_type") == "warehouse":
                    pins.add((ancestor.project_id, pin))
                ancestor = db.get(Run, ancestor.previous_id) if ancestor.previous_id else None
        if new_tasks:
            # Keep evidence from excluded siblings AND their ancestors symmetrically.
            for sibling_id in db.scalars(
                select(Run.run_id).where(
                    Run.source == "migration",
                    tuple_(Run.project_id, Run.task_id).in_(new_tasks),
                )
            ):
                if sibling_id not in all_run_ids:
                    pending.add(sibling_id)
    for project_id, pin in pins:
        snapshot = catalog
        if not snapshot or (snapshot.project_id, snapshot.b_snapshot_ref) != (project_id, pin):
            snapshot = PinnedZoneBCatalog.from_session(db, project_id, pin)
        snapshots.append(snapshot)
        for table in snapshot.tables:
            catalog_names.update(table.table_fqn.casefold().split("."))
            catalog_names.update(table.columns)
            restricted.update(
                column
                for column in table.columns
                if re.fullmatch(r"[a-z][a-z0-9_]*_[a-z0-9]+", column)
            )
    if not all_run_ids:
        all_run_ids = set(run_ids)

    def collect_links(links, *, retained=None):
        def classify(formula, *, source_text):
            physical = _formula_restrictions(formula, source_text=source_text)
            if retained:
                # Only undo legacy parser hits from this verified attempt.
                legacy = _physical_formula_identifiers(formula, source_text=source_text)
                retained.difference_update(legacy - physical)
            return physical

        restricted.update(collect_restricted_from_links(links, formula_ids=classify))
        for link in links or ():
            for physical in link.get("physical_evidence", ()):
                referenced_tables.update(physical.get("source_tables", ()))
            raw = link.get("rule")
            if isinstance(raw, dict):
                restricted.update(inline_physical_identifiers(raw.get("assertion") or ""))
                if raw.get("statement_type") == "definition":
                    rule = parse_statement(raw)
                    for line in rule.assertion.splitlines():
                        single = rule.model_copy(update={"assertion": line})
                        names = list(declared_identifiers(single))
                        # Only the unquoted first cell of a dimension flag row is
                        # tentative. Other declarations retain full protection.
                        match = re.match(r"\s*\|\s*([A-Za-z][A-Za-z0-9]*)\s*\|\s*[✅❌]", line)
                        if match and match[1].casefold() in names:
                            name = match[1].casefold()
                            inferred.add(name)
                            names.remove(name)
                        restricted.update(names)

    for rules, mentions in db.execute(
        select(Evidence.rules, Evidence.mentions)
        .where(Evidence.run_id.in_(all_run_ids))
        .execution_options(yield_per=128)
    ):
        collect_links(rules)
        for mention in mentions or ():
            for candidate in mention.get("physical_candidates", ()):
                if column := candidate.get("proposed_column"):
                    restricted.add(column)
                if table := candidate.get("proposed_table_ref"):
                    referenced_tables.add(table)
                    restricted.update(table.split("."))
    for rec in db.scalars(
        select(BatchRecord)
        .where(
            BatchRecord.run_id.in_(all_run_ids),
            BatchRecord.stage.in_(("extract", "repair")),
        )
        .execution_options(yield_per=32)
    ):
        retained = extract_attempt_restricted_identifiers(rec.attempts, strict=True)
        if rec.state == "verified":
            if (
                not isinstance(rec.result, dict)
                or not rec.result
                or not rec.checksum
                or digest(rec.result) != rec.checksum
            ):
                raise AppError.conflict("A_EVIDENCE_STALE", "请重新核对来源")
            parsed = BatchSemanticExtractV2.model_validate(rec.result)
            # Earlier attempts have independent receipts but no replayable results.
            restricted.update(extract_attempt_restricted_identifiers(rec.attempts[:-1]))
            links = [
                {"physical_evidence": [item.model_dump() for item in parsed.physical_evidence]}
            ]
            for group in (
                parsed.core_definitions,
                parsed.formulas_and_grains,
                parsed.filters_and_exclusions,
                parsed.exceptions_and_boundaries,
            ):
                links.extend({"rule": claim.rule.model_dump()} for claim in group)
            collect_links(links, retained=retained)
        restricted.update(retained)
    for snapshot in snapshots:
        for source in referenced_tables:
            for table in snapshot.table_candidates(source):
                restricted.update(table.table_fqn.split("."))
                restricted.update(table.columns)
    restricted = physical_restrictions(restricted)
    # Resolve collisions before constructing the set. A stronger receipt from
    # any sibling or ancestor always wins, independent of database row order.
    proven = catalog_names | {part.casefold() for name in restricted for part in name.split(".")}
    for name in inferred:
        restricted.add(name if name in proven else InferredDimension(name))
    return restricted


def _safe_conflict_quote(rule, restricted) -> str | None:
    from semantica_agent.semantic_audit.grounding import validate_public_content

    assertion = rule.get("assertion")
    if not assertion:
        return None
    if (
        restricted is None
        or _restricted(assertion, restricted)
        or validate_public_content(assertion, restricted_identifiers=restricted)
    ):
        return (
            "公式口径存在业务分歧，请回读原文核对"
            if rule.get("statement_type") == "formula"
            else "口径存在业务分歧，请回读原文核对"
        )
    return assertion


def _safe_scope(raw_scope, restricted) -> str | None:
    from semantica_agent.semantic_audit.grounding import validate_public_content

    if not raw_scope:
        return None
    if (
        restricted is None
        or _restricted(raw_scope, restricted)
        or validate_public_content(raw_scope, restricted_identifiers=restricted)
    ):
        return "适用范围待核对原文"
    return raw_scope


def _safe_alternative(alt, statement_type, restricted):
    from .feedback import digest
    from .native_plan import _ref_contains_restricted

    if not isinstance(alt, dict):
        return alt
    out = dict(alt)
    if out.get("definition"):
        out["definition"] = _safe_conflict_quote(
            dict(assertion=out["definition"], statement_type=statement_type), restricted
        )
    if out.get("ref") and (restricted is None or _ref_contains_restricted(out["ref"], restricted)):
        out["ref"] = f"ref:r_{digest(out['ref'])[:12]}"
    if out.get("path") and (
        restricted is None or _ref_contains_restricted(out["path"], restricted)
    ):
        out["path"] = "受限资产路径"
    return out


_RESTRICTED_UNAVAILABLE = object()


def _matches_recorded_rule(link):
    from .evidence_identity import parse_statement, semantic_fingerprint

    try:
        return semantic_fingerprint(parse_statement(link["rule"])) == link["fingerprint"]
    except (ValueError, TypeError, KeyError):
        return False


def _item(
    row, project_id, *, restricted=None, projection=None, blocker_code=None, blocker_details=None
):
    from .feedback import digest
    from .native_plan import _ref_contains_restricted
    from .semantic_verify import collect_restricted_from_links

    if row.anchor.get("project_id") != project_id:
        raise AppError.conflict("A_EVIDENCE_STALE", "请重新核对来源")
    if restricted is _RESTRICTED_UNAVAILABLE:
        all_restricted = None
    elif restricted is not None:
        all_restricted = set(restricted)
    else:
        all_restricted = collect_restricted_from_links(row.rules)
    links = []
    for link in row.rules:
        rule = link["rule"]
        conflict = link["status"] == "CONFLICTED" and row.status == "CONFLICTED"
        # The quote may contain source-grounded identifiers. Do not publish it
        # or the scope if the persisted rule no longer matches its fingerprint.
        matches = _matches_recorded_rule(link)
        visible = all_restricted if not conflict or matches else None
        label = rule.get("display_label") or rule.get("target")
        show_name = (
            matches
            and visible is not None
            and link["status"] in ("VERIFIED", "MERGED")
            and not _ref_contains_restricted(label, visible)
            and is_safe_public_label(
                rule["target"], label, restricted=visible, require_distinct=False
            )
        )
        alternatives = link.get("alternatives")
        if conflict and isinstance(alternatives, list):
            alternatives = [
                _safe_alternative(alt, rule.get("statement_type"), visible) for alt in alternatives
            ]
        conflict_quote = _safe_conflict_quote(rule, visible) if conflict else None
        raw_target_ref = link.get("target_ref")
        safe_target_ref = (
            f"ref:r_{digest(raw_target_ref)[:12]}"
            if raw_target_ref
            and (visible is None or _ref_contains_restricted(raw_target_ref, visible))
            else raw_target_ref
        )
        raw_paragraph = link.get("paragraph")
        safe_paragraph = (
            f"paragraph:r_{digest(raw_paragraph)[:12]}"
            if raw_paragraph
            and (visible is None or _ref_contains_restricted(raw_paragraph, visible))
            else raw_paragraph
        )
        links.append(
            SynthesisRuleLink.model_validate(
                dict(
                    link,
                    **enrich_rule_link(
                        link,
                        projection or AssetProjection(),
                        restricted=visible if matches else None,
                        mentions=row.mentions,
                        source=row.anchor,
                        blocker_code=blocker_code,
                        blocker_details=blocker_details,
                    ),
                    display_name=label if show_name else None,
                    mapping_refs=_visible_refs(link, "mapping_refs", visible),
                    topic_owners=_visible_refs(link, "topic_owners", visible),
                    **({"alternatives": alternatives} if alternatives is not None else {}),
                    target_ref=safe_target_ref,
                    paragraph=safe_paragraph,
                    conflict_quote=conflict_quote,
                    scope=_safe_scope(rule.get("applicable_scope"), visible),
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


def _visible_refs(link, key, restricted):
    from .native_plan import _ref_contains_restricted

    if restricted is None:
        return []
    return [
        ref
        for ref in link.get(key, [])
        if isinstance(ref, str) and not _ref_contains_restricted(ref, restricted)
    ]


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
                SynthesisEvidencePage.page_of([], 0, page, page_size, version=expected_revision),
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
        query = query.order_by(Evidence.run_id, Evidence.fingerprint)
        total, entries = scalar_page(db, query, (page - 1) * page_size, page_size)
        page_ids = {row.run_id for row in entries}
        all_proposal_run_ids = {r.run_id for r in runs}
        try:
            restricted = _run_restricted(db, all_proposal_run_ids)
        except (AppError, ValueError, TypeError, KeyError):
            restricted = _RESTRICTED_UNAVAILABLE
        shown = [r for r in runs if r.run_id in page_ids or not total]
        proposals = proposal_outcomes(db, project_id, {proposal_id})
        histories = review_history(db, shown)
        by_run = {r.run_id: r for r in shown}
        receipts = verification_summaries(db, shown, settings=request.app.state.settings)
        projection = review_assets(
            db, runs[0], entries, user_id=actor.user.user_id, settings=request.app.state.settings
        )
        result = SynthesisEvidencePage.page_of(
            version=expected_revision,
            runs=[
                run_detail(
                    db,
                    r,
                    restricted=restricted,
                    proposals=proposals,
                    histories=histories,
                    receipts=receipts,
                )
                for r in shown
            ],
            items=[
                _item(
                    row,
                    project_id,
                    restricted=restricted,
                    projection=projection,
                    blocker_code=by_run[row.run_id].blocker_code,
                    blocker_details=by_run[row.run_id].blocker_details,
                )
                for row in entries
            ],
            page=page,
            page_size=page_size,
            total=total,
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
    with _read_run(request, project_id, synthesis_run_id) as (db, run, _):
        if expected_version is not None and run.version != expected_version:
            raise _version_changed()
        filters = [Evidence.run_id == run.run_id]
        if status:
            filters.append(Evidence.status == status)
        query = select(Evidence).where(*filters).order_by(Evidence.fingerprint)
        total, entries = scalar_page(db, query, (page - 1) * page_size, page_size)
        try:
            restricted = _run_restricted(db, _planning_run_ids(db, run))
        except (AppError, ValueError, TypeError, KeyError):
            restricted = _RESTRICTED_UNAVAILABLE
        projection = review_assets(
            db,
            run,
            entries,
            user_id=require_actor(request).user.user_id,
            settings=request.app.state.settings,
        )
        items = [
            _item(
                row,
                project_id,
                restricted=restricted,
                projection=projection,
                blocker_code=run.blocker_code,
                blocker_details=run.blocker_details,
            )
            for row in entries
        ]
        data = SynthesisEvidencePage.page_of(items, total, page, page_size, version=run.version)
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


@router.post(ROOT + "/review")
def review_migration_run(
    request: Request,
    response: Response,
    project_id: str,
    synthesis_run_id: str,
    body: MigrationReviewCommand,
) -> ApiEnvelope[SynthesisControlResult]:
    return _control(request, response, project_id, synthesis_run_id, body.decision, body)
