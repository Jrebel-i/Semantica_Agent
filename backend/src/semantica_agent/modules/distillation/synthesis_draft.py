"""Materialize verified business rules in a worker transaction. Never write Zone C."""

from dataclasses import asdict

from pydantic import ValidationError
from sqlalchemy import select

from semantica_agent.modules.iam.usecases import _utc_now, resolve_job_actor
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.semantics.batch_validator import BatchFileChangeInput
from semantica_agent.modules.semantics.models import ZoneCFile
from semantica_agent.modules.semantics.validator import load_strict_yaml
from semantica_agent.modules.warehouse.publication import lock_project

from .evidence_identity import Rule, semantic_fingerprint
from .evidence_ledger import Evidence, Run, coverage, invalid
from .evidence_sources import reauthorize
from .feedback import digest
from .models import DistillationProposal, DistillationRevision
from .synthesis_candidate import validate_candidate
from .synthesis_preview import merged_anchors, prepare_preview
from .usecases import _create_frozen_proposal_record, reviewed_files, verify_review_evidence


def _ontology(db, run):
    concepts = {}
    rules = {}
    rows = db.scalars(
        select(Evidence)
        .where(Evidence.run_id == run.run_id, Evidence.status == "MERGED")
        .order_by(Evidence.fingerprint)
    )
    for source in rows:
        for link in source.rules:
            try:
                rule = Rule.model_validate(link.get("rule"))
            except ValidationError:
                raise invalid() from None
            key = semantic_fingerprint(rule)
            if (
                link["status"] != "MERGED"
                or key != link["fingerprint"]
                or rule.target != run.target
                or rule.formula is not None
                or rule.statement_type == "formula"
            ):
                raise invalid()
            subject = (rule.target, rule.business_domain, rule.object, rule.applicable_scope)
            ref = "concept:migration__c" + digest(*subject)[:24]
            scope = " · ".join(subject[1:])
            concept = concepts.setdefault(
                ref,
                dict(
                    ref=ref,
                    display_name=run.target,
                    description=scope,
                    concept_type="ValueType",
                    extends="String",
                    origin="migration",
                    evidence_refs=[],
                ),
            )
            if source.fingerprint not in concept["evidence_refs"]:
                concept["evidence_refs"].append(source.fingerprint)
            if key in rules:
                continue
            details = [rule.assertion, *["条件 · " + term for term in rule.conditions]]
            details.extend([f"单位 {rule.unit} · 精度 {rule.precision} · 粒度 {rule.grain}"])
            item = dict(
                ref="rule:migration__r" + key,
                display_name=run.target,
                description="\n".join(details),
                scope=scope,
                concept_refs=[ref],
            )
            for field in ("effective_from", "effective_to", "exceptions"):
                if value := getattr(rule, field):
                    item[field] = value
            rules[key] = item
    if not rules:
        raise invalid()
    return dict(
        layer="ontology",
        template_version=3,
        concepts=[concepts[k] for k in sorted(concepts)],
        rules=[rules[k] for k in sorted(rules)],
    )


def _changes(db, run, path, doc):
    files = []
    existing = db.scalar(select(ZoneCFile).filter_by(project_id=run.project_id, file_path=path))
    prior = load_strict_yaml(existing.yaml_content) if existing else None
    if run.proposal_id:
        revision = db.scalar(
            select(DistillationRevision).filter_by(
                project_id=run.project_id, proposal_id=run.proposal_id, revision=run.revision
            )
        )
        if not revision:
            raise invalid()
        verify_review_evidence(revision)
        for file in reviewed_files(revision)[0]:
            if file["file_path"] == path:
                prior = load_strict_yaml(file["yaml_content"])
            else:
                files.append(
                    BatchFileChangeInput(
                        file["file_path"], file["operation"], yaml_content=file["yaml_content"]
                    )
                )
    if prior:
        parent = db.get(Run, run.previous_id) if run.previous_id else None
        if prior == doc and not (parent and run.proposal_id and parent.revision == run.revision):
            return []
        if not all(
            c.get("origin") == "migration" and c["ref"].startswith("concept:migration__")
            for c in prior["concepts"]
        ) or any(not r["ref"].startswith("rule:migration__") for r in prior.get("rules", [])):
            raise invalid()
    files.append(BatchFileChangeInput(path, "update" if existing else "create", structured_doc=doc))
    return files


def materialize(db, run, *, settings, user_id):
    """Called only by the guarded migration worker when all required evidence has merged."""
    db.flush()
    live = db.get(Run, run.run_id, with_for_update=True, populate_existing=True)
    if (
        not live
        or live.project_id != run.project_id
        or live.version != run.version
        or live.frozen.get("project_id") != live.project_id
        or live.source != "migration"
        or live.phase != "merged"
        or live.blocker
        or coverage(db, live.run_id)["blocked"]
    ):
        raise invalid()
    lock_project(db, live.project_id)
    reauthorize(db, user_id=user_id, settings=settings, frozen=live.frozen)
    path = f"ontology/migration_{digest(live.target)[:24]}.yaml"
    changes = _changes(db, live, path, _ontology(db, live))
    if not changes:
        return None
    if live.proposal_id:
        return prepare_preview(db, live, settings=settings, user_id=user_id, changes=changes)
    result = validate_candidate(db, live, user_id=user_id, settings=settings, changes=changes)
    duplicate = db.scalar(
        select(DistillationRevision)
        .join(
            DistillationProposal,
            DistillationProposal.proposal_id == DistillationRevision.proposal_id,
        )
        .where(
            DistillationRevision.project_id == live.project_id,
            DistillationProposal.source == "migration",
            DistillationRevision.manifest_sha256 == result.manifest_sha256,
        )
    )
    if duplicate:
        return None
    actor = resolve_job_actor(db, user_id=user_id, job_id=live.run_id)
    anchors = merged_anchors(db, live)
    item = _create_frozen_proposal_record(
        db,
        project=db.get(Project, live.project_id),
        actor=actor,
        request_id=live.run_id,
        ts=_utc_now(),
        source="migration",
        title=live.target,
        summary="业务文档归并，待人工核对",
        prepared_files=[asdict(file) for file in result.prepared_files],
        base_commits=result.base_commits,
        manifest_sha256=result.manifest_sha256,
        impact_summary=result.impact_summary,
        evidence_refs=[],
        evidence_items=[a.model_dump() for a in anchors.values()],
        pending_items=[],
        conflicts=[],
        field_pairs=[],
        ambiguities=[],
        clarifications={},
        decision_rationale="",
    )
    live.proposal_id = item.proposal_id
    live.revision = item.current_revision
    db.flush()
    return item
