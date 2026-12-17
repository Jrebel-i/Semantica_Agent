"""Materialize one task's verified native changes in the fenced worker transaction."""

import json
from dataclasses import asdict

from sqlalchemy import select

from semantica_agent.modules.iam.usecases import _utc_now, resolve_job_actor
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.semantics.batch_validator import BatchFileChangeInput
from semantica_agent.modules.semantics.ledger import analyze
from semantica_agent.modules.semantics.mapping_types import build_assets
from semantica_agent.modules.semantics.validator import load_zone_c
from semantica_agent.modules.warehouse.publication import lock_project

from .evidence_identity import parse_statement, semantic_fingerprint
from .evidence_ledger import Evidence, Run, _record, coverage, invalid
from .evidence_sources import reauthorize
from .feedback import digest
from .models import DistillationProposal, DistillationRevision
from .native_plan import Claim, NativePlan
from .statement_identity import asset_identity
from .synthesis_candidate import validate_candidate
from .synthesis_preview import current_runs, prepare_preview
from .topic_evidence import freeze_topics
from .usecases import (
    CreateProposalRequest,
    EvidenceAnchorInput,
    _create_frozen_proposal_record,
    _load_baseline_file_records,
    _unassigned,
    reviewed_files,
    verify_review_evidence,
)


def check_routes(db, proposal, runs):
    """An edited draft must still implement its verified statements at approval time."""
    revision = db.scalar(
        select(DistillationRevision).filter_by(
            project_id=proposal.project_id,
            proposal_id=proposal.proposal_id,
            revision=proposal.current_revision,
        )
    )
    if not revision:
        raise invalid()
    docs = {
        p: r.structured_doc for p, r in _load_baseline_file_records(db, proposal.project_id).items()
    }
    topics = verify_review_evidence(revision).get("topic_evidence", [])
    changed_topics = set()
    for file in reviewed_files(revision)[0]:
        path = file["file_path"]
        if file["operation"] == "delete":
            docs.pop(path, None)
        else:
            docs[path] = load_zone_c(path, file["yaml_content"])
            if file["layer"] == "knowledge":
                changed_topics.add(docs[path]["ref"])
    assets = build_assets(docs, include_yaml=False)
    for row in db.scalars(
        select(Evidence).where(
            Evidence.run_id.in_([r.run_id for r in runs]), Evidence.status == "MERGED"
        )
    ):
        for link in row.rules:
            if link.get("destination") in ("skip", "unassigned"):
                continue
            asset = assets.get(link.get("target_ref"))
            if not asset:
                raise invalid()
            if asset_identity(asset) != link.get("asset_identity"):
                raise invalid()
            for cref, expected_identity in (link.get("concept_identities") or {}).items():
                concept = assets.get(cref)
                if not concept or asset_identity(concept) != expected_identity:
                    raise invalid()
            if paragraph := link.get("paragraph"):
                ref = paragraph.partition("#")[0]
                if (
                    ref not in assets
                    or sum(
                        p["content_sha256"] == link.get("paragraph_sha256")
                        for p in assets[ref].payload["sections"]
                    )
                    != 1
                ):
                    raise invalid()
                if ref in changed_topics:
                    fields = ("doc_id", "version_id", "start_line", "end_line")
                    original = tuple(row.anchor[k] for k in fields)
                    if not any(
                        t["knowledge_ref"] == ref
                        and t["content_sha256"] == link["paragraph_sha256"]
                        and not t["needs_rebind"]
                        and any(
                            tuple(span.get(k) for k in fields) == original
                            for span in t["source_evidence_refs"]
                        )
                        for t in topics
                    ):
                        raise invalid()
                elif link.get("topic_binding_required"):
                    raise invalid()


def _claims(db, runs):
    claims = {}
    targets = {run.run_id: run.target for run in runs}
    for row in db.scalars(
        select(Evidence)
        .where(Evidence.run_id.in_(targets), Evidence.status == "MERGED")
        .order_by(Evidence.fingerprint)
    ):
        for link in row.rules:
            statement = parse_statement(link["rule"])
            key = semantic_fingerprint(statement)
            if (
                key != link["fingerprint"]
                or statement.target != targets[row.run_id]
                or link["status"] != "MERGED"
            ):
                raise invalid()
            claims.setdefault(key, Claim(statement)).sources.append(row)
    return claims


def _anchors(claims):
    for c in claims:
        for span in c.spans():
            yield EvidenceAnchorInput(
                evidence_id=digest(c.ref, span.model_dump()), target_ref=c.ref, **span.model_dump()
            )


def _record_routes(db, runs, claims, user_id, plan):
    assets = build_assets(plan.docs, include_yaml=False)
    bound = {binding.knowledge_ref for binding in plan.bindings}
    for run in runs:
        run.version += 1
        rows = db.scalars(select(Evidence).filter_by(run_id=run.run_id, status="MERGED"))
        for row in rows:
            links = []
            for link in row.rules:
                c = claims[link["fingerprint"]]
                status = "CONFLICTED" if c.destination == "conflict" else "MERGED"
                concept_identities = (
                    {
                        cref: asset_identity(assets[cref])
                        for cref in assets[c.ref].payload.get("concept_refs", [])
                        if cref in assets
                    }
                    if c.ref in assets and assets[c.ref].kind == "rule"
                    else {}
                )
                links.append(
                    dict(
                        link,
                        asset_identity=asset_identity(assets[c.ref]) if c.ref in assets else None,
                        **(
                            {"concept_identities": concept_identities} if concept_identities else {}
                        ),
                        topic_binding_required=c.paragraph.partition("#")[0] in bound,
                        destination=c.destination,
                        target_ref=c.ref,
                        paragraph=c.paragraph,
                        paragraph_sha256=c.paragraph_sha256,
                        reason=c.reason,
                        status=status,
                        alternatives=c.other,
                    )
                )
                if status == "CONFLICTED":
                    row.status = status
                    run.phase, run.blocker = "blocked", c.reason
            row.rules = links
            row.reason = next(link["reason"] for link in links if link["status"] == row.status)
            _record(db, run, row, user_id)
    db.flush()


def _preview(db, run, changes, plan, settings, user_id):
    prior = db.scalar(
        select(DistillationRevision).filter_by(
            project_id=run.project_id, proposal_id=run.proposal_id, revision=run.revision
        )
    )
    if not prior:
        raise invalid()
    verify_review_evidence(prior)
    paths = {f.file_path: f for f in changes}
    for f in reviewed_files(prior)[0]:
        path = f["file_path"]
        if path in paths:
            change = paths[path]
            if path in plan.augmented:
                continue
            if (
                f["structured_doc"] != change.structured_doc
                and f["yaml_content"] != change.yaml_content
            ):
                run.phase, run.blocker = "blocked", f"{path} 与人工稿存在差异，请核对文件后重新分析"
                return None
        else:
            changes.append(
                BatchFileChangeInput(path, f["operation"], yaml_content=f["yaml_content"])
            )
    if (
        run.source == "migration"
        and not run.previous_id
        and len(changes) == len(reviewed_files(prior)[0])
    ):
        return None
    return prepare_preview(
        db, run, settings=settings, user_id=user_id, changes=changes, topic_bindings=plan.bindings
    )


def materialize(db, run, *, settings, user_id):
    db.flush()
    if db.info.get("synthesis_locked") != (db.get_transaction(), run.run_id):
        lock_project(db, run.project_id)
    live = db.get(Run, run.run_id, populate_existing=True)
    if (
        not live
        or live.version != run.version
        or live.frozen.get("project_id") != live.project_id
        or (live.source != "migration" and not live.proposal_id)
        or live.phase != "merged"
        or live.blocker
        or coverage(db, live.run_id, before_routing=True)["blocked"]
    ):
        raise invalid()
    reauthorize(db, user_id=user_id, settings=settings, frozen=live.frozen)
    warehouse = live.frozen["project_type"] == "warehouse"
    runs = [live]
    if warehouse and not live.proposal_id:
        # The last completed target sees all committed peers under the project lock.
        runs = list(
            db.scalars(
                select(Run)
                .filter_by(project_id=live.project_id, task_id=live.task_id, source="migration")
                .order_by(Run.target)
            )
        )
        if any(r.phase != "merged" or r.blocker for r in runs):
            return None
        if any(
            r.frozen != live.frozen
            or r.user_id != live.user_id
            or coverage(db, r.run_id, before_routing=True)["blocked"]
            for r in runs
        ):
            raise invalid()
    planning_runs = runs
    if warehouse and live.proposal_id and live.previous_id:
        proposal = db.scalar(
            select(DistillationProposal).filter_by(
                project_id=live.project_id, proposal_id=live.proposal_id
            )
        )
        if not proposal or proposal.current_revision != live.revision:
            raise invalid()
        active = current_runs(db, proposal, lock=False)
        if not any(
            peer.run_id == live.previous_id and peer.target == live.target for peer in active
        ):
            raise invalid()
        planning_runs = [live]
        for peer in active:
            if peer.target == live.target:
                continue
            if (
                peer.revision != live.revision
                or peer.frozen != live.frozen
                or peer.phase != "merged"
                or peer.blocker
            ):
                live.phase, live.blocker = (
                    "blocked",
                    "同提案其他目标的冻结版本已变化，请重建完整迁移任务",
                )
                return None
            planning_runs.append(peer)
    claims = _claims(db, planning_runs)
    docs = {
        path: row.structured_doc
        for path, row in _load_baseline_file_records(db, live.project_id).items()
    }
    plan = NativePlan(docs, list(claims.values()), warehouse)
    if live.proposal_id and live.source not in ("migration", "b_zone_alignment"):
        revision = db.scalar(
            select(DistillationRevision).filter_by(
                project_id=live.project_id, proposal_id=live.proposal_id, revision=live.revision
            )
        )
        if not revision:
            raise invalid()
        verify_review_evidence(revision)
        for file in reviewed_files(revision)[0]:
            if file["operation"] != "delete" and file["layer"] == "ontology":
                plan.include_draft(file["file_path"], file["structured_doc"])
    try:
        changes = plan.build()
    except ValueError as exc:
        if not warehouse and live.source == "migration":
            raise invalid() from None
        live.phase, live.blocker = (
            "blocked",
            str(exc)[:256] if type(exc) is ValueError else "候选格式错误，需复核原文",
        )
        return None
    _record_routes(db, runs, claims, user_id, plan)
    if (
        len(planning_runs) > 1
        and live.proposal_id
        and any(c.destination == "conflict" for c in claims.values())
    ):
        live.phase, live.blocker = "blocked", "业务分歧 · 关联目标仍有未核实的口径"
        return None
    if any(r.blocker for r in runs):
        return None
    project = db.get(Project, live.project_id)
    actor = resolve_job_actor(db, user_id=user_id, job_id=live.run_id)
    for ref, metric in plan.unassigned.items():
        selected = [c for c in claims.values() if c.ref == ref]
        payload = CreateProposalRequest(
            title=metric["display_name"],
            unassigned_metric=metric,
            evidence_items=list(_anchors(selected)),
        )
        item = _unassigned(db, project, actor, payload, live.run_id, _utc_now())
        for c in selected:
            for row in c.sources:
                row.rules = [
                    dict(link, proposal_id=item.proposal_id)
                    if link.get("target_ref") == ref
                    else link
                    for link in row.rules
                ]
    if not changes and not (live.proposal_id and live.source != "migration"):
        return None
    if plan.physical:
        assets = analyze(
            db,
            project,
            plan.docs,
            live.frozen["b_snapshot_ref"],
            current_tree=False,
            include_yaml=False,
        )
        if any(not assets[ref].sql_eligible for ref in plan.physical):
            raise invalid()
    if live.proposal_id:
        return _preview(db, live, changes, plan, settings, user_id)
    result = validate_candidate(db, live, user_id=user_id, settings=settings, changes=changes)
    files = [asdict(f) for f in result.prepared_files]
    freeze_topics(db, live.project_id, files, result.impact_summary, plan.bindings, 1)
    anchors = [
        a.model_dump()
        for a in _anchors(
            c
            for c in claims.values()
            if c.destination not in ("skip", "unassigned", "reference", "reuse")
        )
    ]
    prior = db.execute(
        select(DistillationProposal, DistillationRevision)
        .join(
            DistillationRevision,
            (DistillationProposal.proposal_id == DistillationRevision.proposal_id)
            & (DistillationProposal.current_revision == DistillationRevision.revision),
        )
        .where(
            DistillationProposal.project_id == live.project_id,
            DistillationProposal.source == "migration",
            DistillationProposal.status.in_(("pending_review", "approved")),
            DistillationRevision.manifest_sha256 == result.manifest_sha256,
        )
    )
    for proposal, revision in prior:
        if json.loads(revision.evidence_items_json) == anchors and verify_review_evidence(
            revision
        ).get("topic_evidence") == result.impact_summary.get("topic_evidence"):
            for peer in runs:
                peer.proposal_id = proposal.proposal_id
                peer.revision = proposal.current_revision
            db.flush()
            return None
    title = next(
        (c.statement.target for c in claims.values() if c.destination == "topic"), runs[0].target
    )
    item = _create_frozen_proposal_record(
        db,
        project=project,
        actor=actor,
        request_id=live.run_id,
        ts=_utc_now(),
        source="migration",
        title=title,
        summary="跨篇迁移，待人工核对",
        prepared_files=files,
        base_commits=result.base_commits,
        manifest_sha256=result.manifest_sha256,
        impact_summary=result.impact_summary,
        evidence_refs=[],
        evidence_items=anchors,
        pending_items=[],
        conflicts=[],
        field_pairs=[],
        ambiguities=[],
        clarifications={},
        decision_rationale="",
    )
    for peer in runs:
        peer.proposal_id = item.proposal_id
        peer.revision = item.current_revision
    db.flush()
    return item
