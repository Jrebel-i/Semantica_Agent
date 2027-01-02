"""Materialize one task's verified native changes in the fenced worker transaction."""

import json
import logging
import re
from collections import defaultdict
from dataclasses import asdict
from functools import cache
from graphlib import CycleError, TopologicalSorter
from os.path import basename

from sqlalchemy import func, select, tuple_

from semantica_agent.core.errors import AppError
from semantica_agent.modules.documents.models import ZoneADocumentVersion
from semantica_agent.modules.iam.usecases import _utc_now, resolve_job_actor
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.semantics.batch_validator import BatchFileChangeInput
from semantica_agent.modules.semantics.dependencies import downstream
from semantica_agent.modules.semantics.ledger import analyze
from semantica_agent.modules.semantics.mapping_types import build_assets
from semantica_agent.modules.semantics.validator import load_zone_c
from semantica_agent.modules.warehouse.publication import lock_project
from semantica_agent.semantic_audit.grounding import validate_public_content
from semantica_agent.semantic_audit.markdown_projection import project_markdown

from . import approved_evidence
from .business_formula import _SUMMARY_VERB, FormulaClass, analyze_business_formula
from .evidence_identity import (
    Rule,
    _public_name,
    equivalent_formula_surfaces,
    evidence_fingerprint,
    overlaps,
    parse_statement,
    semantic_fingerprint,
)
from .evidence_ledger import Decision, Evidence, Run, _record, coverage, invalid
from .evidence_sources import reauthorize
from .feedback import digest
from .field_label_evidence import _original
from .filter_facts import FilterFact, public_filter_text, verify_delivered_facts
from .mapping_evidence import receipts_for
from .migration_topics import is_explanatory_note_rule
from .models import DistillationProposal, DistillationRevision
from .native_plan import (
    Claim,
    NativePlan,
    PlanBlocker,
    _aliases,
    _contains_provenance,
    _has_provenance_assignment,
    _norm_operand,
    _operands,
    _parse_scope,
    _scope,
    is_pure_provenance_metadata,
)
from .public_projection import _restricted, exposes_identifier, project_public_prose
from .semantic_reduce import _context, covers_reference
from .sql_variant_admission import PinnedZoneBCatalog
from .sql_variant_plan import (
    _aggregate_metadata_owner,
    _equivalent_formula_groups,
    document_variants,
    has_physical_context,
    is_aggregate_shorthand_surface,
    source_pairs,
    structured_evidence,
    verified_aggregate_group,
)
from .statement_identity import asset_identity
from .synthesis_candidate import validate_candidate
from .synthesis_preview import (
    _EXCLUDED_DESTINATIONS,
    current_runs,
    excluded_evidence_spans,
    is_inactive_doc,
    is_span_excluded,
    prepare_preview,
    publication_closed,
    quarantine_overlap_run_ids,
    span_tuple,
)
from .synthesis_review import BlockerKind, set_run_blocker
from .target_triage import _norm_text, is_safe_public_label
from .topic_evidence import SourceSpan, freeze_topics, signature
from .usecases import (
    CreateProposalRequest,
    EvidenceAnchorInput,
    PendingVerificationItemInput,
    _build_proposal_detail,
    _create_frozen_proposal_record,
    _load_baseline_file_records,
    _maybe_auto_approve_in_session,
    _unassigned,
    reviewed_files,
    verify_review_evidence,
)


def _physical_identity(assets, metric):
    if not metric or metric.kind != "metric" or not metric.dataset:
        raise invalid()
    dataset = assets.get("dataset:" + metric.dataset)
    if not dataset or dataset.kind != "dataset":
        raise invalid()
    data = dataset.payload
    return dict(
        table_fqn=data["source"],
        grain=sorted(data["grain"]),
        fields={name: field["expression"]["sql"] for name, field in data["fields"].items()},
        required_filters=sorted(metric.payload.get("required_filters", [])),
        supported_dimensions=sorted(metric.payload.get("supported_dimensions", [])),
    )


def _mapping_identities(assets, target, refs):
    """Bind the verified concept to its exact mapping and executable dataset."""
    identities = {}
    for ref in refs:
        binding = assets.get(ref)
        if not target or not binding or binding.kind != "binding" or not binding.dataset:
            raise invalid()
        concepts = (
            [target.ref] if target.kind == "concept" else target.payload.get("concept_refs", [])
        )
        dataset = assets.get("dataset:" + binding.dataset)
        if (
            not dataset
            or dataset.kind != "dataset"
            or binding.payload["concept_ref"] not in concepts
        ):
            raise invalid()
        data = dataset.payload
        identities[ref] = digest(
            binding.payload,
            data["source"],
            sorted(data["grain"]),
            {name: f["expression"] for name, f in data["fields"].items()},
        )
    return identities


def _span_key(anchor):
    return tuple(anchor[k] for k in SourceSpan.model_fields)


def _note_identity(topic):
    return digest(
        topic["knowledge_ref"],
        topic["content_sha256"],
        sorted(_span_key(s) for s in topic["source_evidence_refs"]),
    )


def _note_identities(asset, assets, topics):
    identities = {}
    for link in asset.payload.get("knowledge_refs", []):
        if link.get("purpose") != "explanation":
            continue
        ref = link["ref"]
        topic = assets.get(ref)
        if not topic or topic.kind != "knowledge":
            raise invalid()
        sections = {s["section_anchor"]: s["content_sha256"] for s in topic.payload["sections"]}
        bound = [t for t in topics if t["knowledge_ref"] == ref]
        if len(bound) != len(sections) or {t["section_anchor"] for t in bound} != sections.keys():
            raise invalid()
        identities[ref] = digest(
            topic.payload["content_sha256"],
            topic.payload["display_name"],
            [
                (s["section_anchor"], s["heading_path"], s["content_sha256"])
                for s in topic.payload["sections"]
            ],
        )
        for binding in bound:
            anchor = binding["section_anchor"]
            if binding.get("needs_rebind") or sections[anchor] != binding["content_sha256"]:
                raise invalid()
            identities[f"{ref}#{anchor}"] = _note_identity(binding)
    return identities


def _unbound_identity(link, asset, assets, topics, anchor):
    if (
        not asset
        or asset.kind != "pending_metric"
        or link["fingerprint"] != semantic_fingerprint(parse_statement(link["rule"]))
    ):
        raise invalid()
    refs = asset.payload.get("knowledge_refs", [])
    paragraph = link["paragraph"]
    if not paragraph and (link["paragraph_sha256"] or link.get("topic_binding_required")):
        raise invalid()
    if not refs:
        if paragraph:
            raise invalid()
        return digest(
            asset.ref,
            asset_identity(asset),
            asset.payload,
            link["unbound_variant"],
            link["fingerprint"],
            _span_key(anchor),
        )
    ref = refs[0]["ref"]
    topic = assets.get(ref)
    if not topic or topic.kind != "knowledge" or refs != [dict(ref=ref, purpose="explanation")]:
        raise invalid()
    sections = {s["section_anchor"]: s["content_sha256"] for s in topic.payload["sections"]}
    bindings = {t["section_anchor"]: t for t in topics if t["knowledge_ref"] == ref}
    if sections.keys() != bindings.keys() or any(
        t.get("needs_rebind") or t["content_sha256"] != sections[key] for key, t in bindings.items()
    ):
        raise invalid()
    if paragraph:
        target, _, section = paragraph.partition("#")
        if (
            target != ref
            or section not in sections
            or sections[section] != link["paragraph_sha256"]
        ):
            raise invalid()
        if not any(
            _span_key(s) == _span_key(anchor) for s in bindings[section]["source_evidence_refs"]
        ):
            raise invalid()
    return digest(
        asset.ref,
        asset_identity(asset),
        asset.payload,
        link["unbound_variant"],
        link["fingerprint"],
        _span_key(anchor),
        ref,
        topic.payload["content_sha256"],
        {k: _note_identity(v) for k, v in bindings.items()},
        *([] if paragraph else ["structured"]),
    )


def _aggregate_occurrences(claim):
    key = semantic_fingerprint(claim.statement)
    return [(row.run_id, row.fingerprint, key) for row in claim.sources]


def _aggregate_manifests(claims, document_lines):
    """Bind all original metadata occurrences to their owner, including method-only rows."""
    occurrences = defaultdict(list)
    for claim in claims:
        if not claim.ref or not is_aggregate_shorthand_surface(claim.statement):
            continue
        pairs = source_pairs(claim)
        if len(pairs) == 1 and verified_aggregate_group(claim, document_lines(next(iter(pairs)))):
            occurrences[claim.ref].extend(_aggregate_occurrences(claim))
    return _manifest_digests(occurrences, claims)


def _manifest_digests(occurrences, claims):
    """Include every formula occurrence alongside its independently verified metadata."""
    for claim in claims:
        if claim.ref in occurrences and claim.statement.statement_type == "formula":
            occurrences[claim.ref].extend(_aggregate_occurrences(claim))
    return {ref: digest(ref, sorted(items)) for ref, items in occurrences.items()}


def _recorded_manifests(db, runs):
    """Recover group membership from the append-only ledger even if live links vanished."""
    recorded = defaultdict(set)
    legacy = defaultdict(list)
    if not runs:
        return recorded, legacy
    latest = (
        select(Decision.run_id, Decision.fingerprint, func.max(Decision.version))
        .where(Decision.run_id.in_([run.run_id for run in runs]))
        .group_by(Decision.run_id, Decision.fingerprint)
    )
    for decision in db.scalars(
        select(Decision).where(
            tuple_(Decision.run_id, Decision.fingerprint, Decision.version).in_(latest),
            Decision.status == "MERGED",
        )
    ):
        for link in decision.rules:
            if "aggregate_manifest" in link:
                recorded[link["target_ref"]].add(link["aggregate_manifest"])
            elif "shorthand_identity" in link:
                legacy[link["target_ref"]].append(link["shorthand_identity"])
    return recorded, legacy


def _shorthand_identity(row, link):
    return digest(
        row.anchor, row.fingerprint, link["fingerprint"], link["destination"], link["target_ref"]
    )


def _variant_source_identity(row, link):
    return digest(
        row.anchor,
        row.fingerprint,
        link["fingerprint"],
        link.get("physical_evidence"),
        link.get("mention_ids"),
        row.mentions,
    )


def _check_process_paragraphs(link, asset, topics, changed_topics, anchor):
    children = link.get("process_paragraphs")
    if (
        not children
        or not asset
        or asset.kind != "knowledge"
        or digest(asset.ref, children, anchor) != link.get("process_identity")
        or link.get("paragraph") != asset.ref + "#" + children[0]["section_anchor"]
        or link.get("paragraph_sha256") != children[0]["content_sha256"]
    ):
        raise invalid()
    changed = asset.ref in changed_topics
    if link.get("topic_binding_required") and not changed:
        raise invalid()
    bindings = {}
    for topic in topics:
        if topic["knowledge_ref"] == asset.ref:
            if topic["section_anchor"] in bindings:
                raise invalid()
            bindings[topic["section_anchor"]] = topic
    # A single forward cursor consumes each occurrence at most once, in source order.
    sections = iter(asset.payload["sections"])
    for child in children:
        expected = signature(child)
        for section in sections:
            if signature(section) != expected:
                continue
            key = section["section_anchor"]
            if not changed:
                if key == child["section_anchor"]:
                    break
                continue
            binding = bindings.get(key)
            if (
                binding
                and binding["content_sha256"] == child["content_sha256"]
                and not binding["needs_rebind"]
                and any(
                    _span_key(span) == _span_key(anchor) for span in binding["source_evidence_refs"]
                )
            ):
                break
        else:
            raise invalid()


def check_routes(db, proposal, runs, *, actor_user_id=None):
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
    impact = verify_review_evidence(revision)
    if actor_user_id is not None and impact.get("review_only_blocker"):
        raise AppError.conflict("DISTILL_REVIEW_ONLY_BLOCKED", "只审阻断提案禁止直接批准或提交")
    topics = impact.get("topic_evidence", [])
    if not publication_closed(
        db,
        runs,
        json.loads(revision.evidence_items_json),
        topics,
        json.loads(revision.evidence_refs_json),
    ):
        raise invalid()
    baseline_docs = docs.copy()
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
    signed_anchors = {
        (item.get("target_ref") or "", _span_key(item))
        for item in json.loads(revision.evidence_items_json)
        if item.get("source_type") == "zone_a"
        and all(item.get(k) is not None for k in SourceSpan.model_fields)
    }

    @cache
    def document_lines(pair):
        version = ZoneADocumentVersion
        text = db.scalar(
            select(version.normalized_text).where(
                version.project_id == proposal.project_id,
                version.doc_id == pair[0],
                version.version_id == pair[1],
            )
        )
        return text.splitlines() if text else []

    route_sources = defaultdict(list)
    provenance_skips = []
    substantive_owners = set()
    executable_lines = {}
    physical_refs = set()
    routed_rules = {}
    routed_refs = defaultdict(set)
    unsigned_reuse = set()
    unsigned_routes = set()
    shorthand_routes = {}
    shorthand_identities = defaultdict(list)
    manifests = defaultdict(set)
    formula_routes = []
    route_kinds = {"rule": "rule", "metric": "metric", "pending_metrics": "pending_metric"}
    for row in db.scalars(
        select(Evidence).where(
            Evidence.run_id.in_([r.run_id for r in runs]), Evidence.status == "MERGED"
        )
    ):
        # Only transient sources without a run can lack a ledger status.
        if row.status != "MERGED" and (runs or row.run_id is not None or row.status is not None):
            raise invalid()
        if not row.rules:
            raise invalid()
        for link in row.rules:
            destination = link.get("destination")
            if destination == "review_blocker":
                raise invalid()
            asset = assets.get(link.get("target_ref"))
            if "note_identities" in link:
                if not asset or _note_identities(asset, assets, topics) != link["note_identities"]:
                    raise invalid()
                try:
                    expected_facts = [
                        FilterFact.model_validate(item) for item in link["delivered_facts"]
                    ]
                except (KeyError, TypeError, ValueError):
                    raise invalid() from None
                if any(
                    (asset.ref, _span_key(span.model_dump())) not in signed_anchors
                    for fact in expected_facts
                    for span in fact.spans
                ):
                    raise invalid()
                reachable = [
                    assets[r["ref"]].payload
                    for r in asset.payload.get("knowledge_refs", [])
                    if r["ref"] in assets
                ]
                if not verify_delivered_facts(
                    asset, reachable, expected_facts, topic_bindings=topics
                )["ok"]:
                    raise invalid()
                if asset.kind == "metric" and link.get("physical_identity"):
                    # Mirror the planner's exact alias exemption only after checking
                    # the delivered paragraph and its underlying dataset binding.
                    for fact in expected_facts:
                        field = assets.get(f"field:{asset.dataset}.{fact.public_field}")
                        if not (
                            fact.needs_prose
                            and fact.operator
                            and field
                            and re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]{0,47}", fact.public_field)
                            and (field.column or "").casefold()
                            == fact.field_name.split(".")[-1].strip('"`').casefold()
                        ):
                            continue
                        owner = assets[fact.knowledge_ref] if fact.knowledge_ref else asset
                        text = owner.payload["markdown" if fact.knowledge_ref else "description"]
                        executable_lines[owner.ref, text, public_filter_text(fact)] = (
                            fact.public_field
                        )
            try:
                rule = parse_statement(link["rule"])
            except (KeyError, ValueError):
                raise invalid() from None
            if isinstance(rule, Rule) and destination != "skip":
                key = semantic_fingerprint(rule)
                dependency_route = destination in route_kinds or destination == "reuse"
                if rule.statement_type in ("definition", "formula") and dependency_route:
                    if link.get("fingerprint") != key or link.get("status", "MERGED") != "MERGED":
                        raise invalid()
                routed_rules[key] = rule
                if asset:
                    if dependency_route:
                        if destination in route_kinds and asset.kind != route_kinds[destination]:
                            raise invalid()
                        if destination == "reuse":
                            unsigned_reuse.add((key, asset.ref))
                        elif (
                            destination == "rule"
                            and (asset.ref, _span_key(row.anchor)) not in signed_anchors
                        ):
                            unsigned_routes.add((key, asset.ref))
                        routed_refs[key].add(asset.ref)
                        route_sources[key].append(row)
                    if rule.statement_type == "formula" and destination in (
                        "metric",
                        "pending_metrics",
                        "reuse",
                    ):
                        manifests[asset.ref].add(link.get("aggregate_manifest"))
                        formula_routes.append((row, rule, asset.ref))
            if "variant_source_identity" in link and (
                semantic_fingerprint(rule) != link.get("fingerprint")
                or _variant_source_identity(row, link) != link["variant_source_identity"]
            ):
                raise invalid()
            needs_shorthand = isinstance(rule, Rule) and is_aggregate_shorthand_surface(rule)
            if needs_shorthand or "shorthand_identity" in link:
                if (
                    not needs_shorthand
                    or destination not in ("metric", "pending_metrics", "reuse")
                    or link.get("shorthand_identity") != _shorthand_identity(row, link)
                    or not asset
                    or (asset.kind == "metric" and not link.get("physical_identity"))
                    or (asset.kind == "pending_metric" and not link.get("unbound_identity"))
                    or asset.kind not in ("metric", "pending_metric")
                ):
                    raise invalid()
                origin = tuple(row.anchor.get(k) for k in ("project_id", "doc_id", "version_id"))
                if not all(origin) or origin[0] != proposal.project_id:
                    raise invalid()
                manifests[asset.ref].add(link.get("aggregate_manifest"))
                shorthand_identities[asset.ref].append(link["shorthand_identity"])
                group_key = origin, link["fingerprint"], asset.ref
                shorthand_routes.setdefault(group_key, Claim(rule)).sources.append(row)
            if (
                destination in ("metric", "pending_metrics")
                or "shorthand_identity" in link
                or "physical_identity" in link
                or "unbound_identity" in link
                or link.get("mapping_refs")
                or link.get("topic_owners")
            ) and (link.get("target_ref") or "", _span_key(row.anchor)) not in signed_anchors:
                raise invalid()
            mappings = link.get("mapping_refs", [])
            if _mapping_identities(assets, asset, mappings) != link.get("mapping_identities", {}):
                raise invalid()
            physical_refs.update(mappings)
            for owner_ref in link.get("topic_owners", []):
                owner = assets.get(owner_ref)
                if (
                    not owner
                    or not asset
                    or asset.kind != "knowledge"
                    or not any(
                        r["ref"] == asset.ref for r in owner.payload.get("knowledge_refs", [])
                    )
                ):
                    raise invalid()
            if destination == "metric" or "physical_identity" in link:
                if _physical_identity(assets, asset) != link.get("physical_identity"):
                    raise invalid()
                physical_refs.add(asset.ref)
                if note := link.get("note_identity"):
                    refs = {r["ref"] for r in asset.payload.get("knowledge_refs", [])}
                    if not any(
                        t["knowledge_ref"] in refs and _note_identity(t) == note for t in topics
                    ):
                        raise invalid()
            elif "unbound_variant" in link or "unbound_identity" in link:
                variant = link.get("unbound_variant")
                if not variant or link.get("unbound_identity") != _unbound_identity(
                    link, asset, assets, topics, row.anchor
                ):
                    raise invalid()
                if variant.get("signed_rows") and any(
                    (asset.ref, _span_key(span)) not in signed_anchors
                    for source in variant["rows"]
                    for span in source["spans"]
                ):
                    raise invalid()
            elif destination == "skip":
                if rule.statement_type != "skip":
                    pair = (row.anchor.get("doc_id"), row.anchor.get("version_id"))
                    excerpt = (
                        _original(row, document_lines(pair))
                        if all(pair) and row.anchor.get("project_id") == proposal.project_id
                        else ""
                    )
                    if (
                        link.get("target_ref")
                        or link.get("mapping_refs")
                        or link.get("topic_owners")
                        or not is_pure_provenance_metadata(rule, excerpt)
                    ):
                        raise invalid()
                    provenance_skips.append(
                        (
                            rule.business_domain,
                            rule.target.casefold(),
                            row.anchor.get("project_id"),
                            row.anchor.get("release_id"),
                            pair[0],
                            pair[1],
                        )
                    )
                continue
            elif destination == "unassigned":
                continue
            if (
                destination not in ("review_blocker",)
                and rule.statement_type not in ("skip", "reference")
                and not _contains_provenance(rule)
            ):
                substantive_owners.add(
                    (
                        rule.business_domain,
                        rule.target.casefold(),
                        row.anchor.get("project_id"),
                        row.anchor.get("release_id"),
                        row.anchor.get("doc_id"),
                        row.anchor.get("version_id"),
                    )
                )
            if not asset or asset_identity(asset) != link.get("asset_identity"):
                raise invalid()
            if asset.kind == "knowledge" and rule.statement_type == "boundary":
                pair = (row.anchor.get("doc_id"), row.anchor.get("version_id"))
                excerpt = (
                    _original(row, document_lines(pair)).strip()
                    if all(pair) and row.anchor.get("project_id") == proposal.project_id
                    else ""
                )
                if (
                    not link.get("topic_owners")
                    or not is_explanatory_note_rule(rule)
                    or excerpt != rule.assertion
                ):
                    raise invalid()
            for cref, expected_identity in (link.get("concept_identities") or {}).items():
                concept = assets.get(cref)
                if not concept or asset_identity(concept) != expected_identity:
                    raise invalid()
            if "process_paragraphs" in link or "process_identity" in link:
                _check_process_paragraphs(link, asset, topics, changed_topics, row.anchor)
            elif paragraph := link.get("paragraph"):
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
                    original = _span_key(row.anchor)
                    if not any(
                        t["knowledge_ref"] == ref
                        and t["content_sha256"] == link["paragraph_sha256"]
                        and not t["needs_rebind"]
                        and any(_span_key(span) == original for span in t["source_evidence_refs"])
                        for t in topics
                    ):
                        raise invalid()
                elif link.get("topic_binding_required"):
                    raise invalid()
    if any(owner not in substantive_owners for owner in provenance_skips):
        raise invalid()
    if any(getattr(run, "frozen", {}).get("project_type") == "warehouse" for run in runs):
        from .synthesis_router import _run_restricted

        try:
            restricted = _run_restricted(db, [run.run_id for run in runs])
        except (ValueError, TypeError, KeyError):
            raise invalid() from None
        for path, doc in docs.items():
            if (
                path.startswith(("ontology/", "semantic_models/", "knowledge/"))
                and baseline_docs.get(path) != doc
                and (
                    _has_provenance_assignment(doc)
                    or exposes_identifier(doc, restricted, executable_lines=executable_lines)
                )
            ):
                raise invalid()
    occurrences = defaultdict(list)
    for (s_origin, _, s_ref), metadata in shorthand_routes.items():
        occurrences[s_ref].extend(_aggregate_occurrences(metadata))
        same_doc_formulas = [
            (Claim(f_rule, [f_row]), f_ref)
            for f_row, f_rule, f_ref in formula_routes
            if tuple(f_row.anchor.get(k) for k in ("project_id", "doc_id", "version_id"))
            == s_origin
        ]
        raw_lines = document_lines(s_origin[1:])
        groups = _equivalent_formula_groups([claim for claim, _ in same_doc_formulas])
        owner = _aggregate_metadata_owner(metadata, groups, raw_lines=raw_lines)
        if not owner:
            raise invalid()
        # All and only the proven occurrences must route to this same asset.
        routed = {id(claim) for claim, ref in same_doc_formulas if ref == s_ref}
        if routed != {id(c) for c in owner} or any(
            not _original(c.sources[0], raw_lines)
            or (
                c is not owner[0]
                and not equivalent_formula_surfaces(owner[0].statement, c.statement)
            )
            for c in owner
        ):
            raise invalid()
    expected = _manifest_digests(
        occurrences, (Claim(rule, [row], ref=ref) for row, rule, ref in formula_routes)
    )
    frozen, legacy = _recorded_manifests(db, runs)
    for ref in manifests.keys() | frozen.keys() | legacy.keys():
        if ref in frozen:
            if ref in legacy or manifests[ref] != frozen[ref] or frozen[ref] != {expected.get(ref)}:
                raise invalid()
        elif ref in legacy or ref in expected:
            # Only independently recorded legacy shorthand predates aggregate manifests.
            if (
                manifests[ref] != {None}
                or not shorthand_identities[ref]
                or (runs and sorted(legacy[ref]) != sorted(shorthand_identities[ref]))
                or (not runs and len(shorthand_identities[ref]) != 1)
            ):
                raise invalid()
        elif manifests[ref] != {None}:
            raise invalid()
    if _formula_dependencies(
        routed_rules.values(),
        _task_targets(db, proposal.project_id, runs),
        baseline_docs,
        reviewed_assets=assets,
        routed_refs=routed_refs,
        unsigned_reuse=unsigned_reuse,
        unsigned_routes=unsigned_routes,
        route_sources=route_sources,
        document_lines=document_lines,
        db=db,
        project_id=proposal.project_id,
    ):
        raise invalid()
    if physical_refs and not revision.b_snapshot_ref:
        raise invalid()
    if physical_refs:
        project = db.get(Project, proposal.project_id)
        if project.project_type == "warehouse":
            analyzed = analyze(
                db,
                project,
                docs,
                revision.b_snapshot_ref,
                current_tree=False,
                include_yaml=False,
                actor_user_id=actor_user_id,
                grain_permission="distill:manage",
            )
            if any(ref not in analyzed or not analyzed[ref].sql_eligible for ref in physical_refs):
                raise invalid()


def quarantined_items(db, runs, *, restricted=(), public_labels=None):
    targets = {run.run_id: run.target for run in runs}
    pending = {}
    for row in db.scalars(
        select(Evidence)
        .where(Evidence.run_id.in_(targets), Evidence.required, Evidence.status == "QUARANTINED")
        .order_by(Evidence.fingerprint)
    ):
        target = targets[row.run_id]
        item_id = "qrn_" + digest(target, row.fingerprint)[:12]
        label = _norm_text(target)
        if _restricted(label, restricted) or validate_public_content(
            label, restricted_identifiers=restricted
        ):
            candidate = (public_labels or {}).get(target)
            label = (
                _norm_text(candidate)
                if is_safe_public_label(label, candidate, restricted=restricted)
                and not _restricted(_norm_text(candidate), restricted)
                else "待核实业务名称"
            )
        description = (
            f"[QUARANTINED] {row.anchor['doc_id']} "
            f"L{row.anchor['start_line']}-L{row.anchor['end_line']}: {row.reason}"
        )
        if (
            _restricted(description, restricted)
            or validate_public_content(row.reason, restricted_identifiers=restricted)
            or (
                label != _norm_text(target)
                and _norm_text(target).casefold() in _norm_text(description).casefold()
            )
        ):
            description = "[QUARANTINED] 来源已隔离，请核对证据台账"
        entry = PendingVerificationItemInput(
            item_id=item_id,
            target_ref=label,
            description=description[:512],
            required=False,
            status="QUARANTINED",
        ).model_dump()
        if pending.setdefault(item_id, entry) != entry:
            raise invalid()
    return [pending[k] for k in sorted(pending)]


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


def _document_texts(db, project_id, claims):
    pairs = {pair for c in claims.values() for pair in source_pairs(c)}
    version = ZoneADocumentVersion
    texts, lines = {}, {}
    with db.no_autoflush:
        rows = db.execute(
            select(
                version.doc_id, version.version_id, version.normalized_text, version.lines_json
            ).where(
                version.project_id == project_id,
                tuple_(version.doc_id, version.version_id).in_(pairs),
            )
        )
        for doc, vid, text, raw_lines in rows:
            texts[doc, vid] = text
            try:
                parsed = json.loads(raw_lines)
            except (ValueError, TypeError):
                raise invalid() from None
            if not isinstance(parsed, list):
                raise invalid()
            lines[doc, vid] = {
                n: SourceSpan(doc_id=doc, version_id=vid, start_line=n, end_line=n)
                for n, (line, entry) in enumerate(zip(text.splitlines(), parsed, strict=False), 1)
                if line.strip()
                and isinstance(entry, dict)
                and entry.get("line_no") == n
                and entry.get("text") == line
            }
    if texts.keys() != pairs:
        raise invalid()
    return texts, lines


def _separate_variants(claims, texts):
    """Keep distinct document filters even when verbatim formulas have the same fingerprint."""
    if not any(len(source_pairs(c)) > 1 for c in claims.values()):
        return claims
    documents = defaultdict(list)
    for claim in claims.values():
        by_document = defaultdict(list)
        for row in claim.sources:
            by_document[row.anchor["doc_id"], row.anchor["version_id"]].append(row)
        for pair, sources in by_document.items():
            documents[pair].append(Claim(claim.statement, sources))
    variants = set()
    for pair, group in documents.items():
        candidates, peers = document_variants(group, texts[pair], {}, {})
        for candidate in candidates:
            peers.extend(candidate.claims)
        variants.update((semantic_fingerprint(c.statement), pair) for c in peers)
        if any(structured_evidence(c) is None for c in group) and has_physical_context(texts[pair]):
            variants.update(
                (semantic_fingerprint(c.statement), pair)
                for c in group
                if c.statement.statement_type == "formula" and structured_evidence(c) is None
            )
    if not variants:
        return claims
    result = {}
    for key, c in claims.items():
        for row in c.sources:
            pair = row.anchor["doc_id"], row.anchor["version_id"]
            group = (key, pair) if (key, pair) in variants else key
            result.setdefault(group, Claim(c.statement)).sources.append(row)
    return result


def _anchors(claims):
    seen = set()
    for c in claims:
        spans = [s.model_dump() for s in c.spans()]
        spans.extend(span.model_dump() for fact in c.delivered_facts for span in fact.spans)
        for row in c.unbound_evidence.get("rows", []):
            spans.extend(row["spans"])
        for span in spans:
            key = digest(c.ref, span)
            if key not in seen:
                seen.add(key)
                yield EvidenceAnchorInput(evidence_id=key, target_ref=c.ref, **span)


def _claim_included(claim, sql_variant_refs):
    return claim.destination not in _EXCLUDED_DESTINATIONS or (
        claim.destination == "reuse"
        and (
            bool(claim.unbound_evidence or claim.mapping_refs or claim.topic_owners)
            or claim.ref in sql_variant_refs
        )
    )


def _excluded_by_target(db, run_ids, *, plan=None):
    if not run_ids:
        return {}
    runs = {
        run.run_id: run.target.casefold()
        for run in db.scalars(select(Run).where(Run.run_id.in_(run_ids)))
        if run.target
    }
    rows_by_target = defaultdict(list)
    for row in db.scalars(select(Evidence).where(Evidence.run_id.in_(run_ids))):
        target = runs.get(row.run_id, "")
        rows_by_target[target].append(row)
    included_by_target = defaultdict(set)
    if plan is not None:
        for claim in plan.claims:
            if not _claim_included(claim, plan.sql_variant_refs):
                continue
            target = claim.statement.target.casefold()
            for row in claim.sources:
                if row.anchor.get("doc_id"):
                    included_by_target[target].add(span_tuple(row.anchor))
    result = {}
    for target, rows in rows_by_target.items():
        if plan is None:
            result[target] = {
                span_tuple(row.anchor)
                for row in rows
                if row.anchor.get("doc_id") and (row.status != "MERGED" or not row.required)
            }
        else:
            result[target] = excluded_evidence_spans(rows, included_by_target[target])
    return result


def _prune_excluded_fresh_bindings(plan, excluded_map):
    if not plan.bindings or not excluded_map:
        return
    reused = {
        c.ref
        for c in plan.claims
        if c.destination == "reuse" and (c.unbound_evidence or c.ref in plan.sql_variant_refs)
    }
    reused_topics = {
        link["ref"]
        for ref in reused
        for link in plan.assets[ref].payload.get("knowledge_refs", [])
        if isinstance(link, dict) and link.get("ref")
    }
    live_assets = build_assets(plan.docs, include_yaml=False)
    targets_by_topic = defaultdict(set)
    for claim in plan.claims:
        target = claim.statement.target.casefold()
        if not target:
            continue
        if claim.ref in live_assets:
            asset = live_assets[claim.ref]
            if asset.kind == "knowledge":
                targets_by_topic[asset.ref].add(target)
            for link in asset.payload.get("knowledge_refs", []):
                if isinstance(link, dict) and link.get("ref"):
                    targets_by_topic[link["ref"]].add(target)
    kept = []
    for binding in plan.bindings:
        topic_excluded = set().union(
            *(excluded_map.get(t, set()) for t in targets_by_topic[binding.knowledge_ref])
        )
        if topic_excluded:
            binding.source_evidence_refs = [
                s
                for s in binding.source_evidence_refs
                if not is_span_excluded(span_tuple(s), topic_excluded)
            ]
        if binding.source_evidence_refs or binding.knowledge_ref in reused_topics:
            kept.append(binding)
    plan.bindings[:] = kept


def _unbound_conflicts(db, pid, plan, prior):
    # Without a topic key the public payload alone cannot distinguish two
    # different operands. Compare private definitions from the approved revision.
    owners = {}
    expected = {}
    for claim in plan.claims:
        ref = claim.ref
        if (
            claim.destination == "reuse"
            and claim.unbound_evidence
            and not plan.assets[ref].payload.get("knowledge_refs")
        ):
            if (ref, None) not in prior:
                raise invalid()
            owner = prior[ref, None][0]
            owners[ref] = (owner.proposal_id, owner.revision)
            expected[ref] = digest(claim.unbound_evidence["definition"])
    if not owners:
        return set()
    found = defaultdict(set)
    for proposal_id, revision, links in db.execute(
        select(Run.proposal_id, Run.revision, Evidence.rules)
        .join(Evidence, Evidence.run_id == Run.run_id)
        .where(
            Run.project_id == pid,
            tuple_(Run.proposal_id, Run.revision).in_(set(owners.values())),
            Evidence.status == "MERGED",
        )
    ):
        for link in links:
            ref = link.get("target_ref")
            if owners.get(ref) == (proposal_id, revision) and link.get("unbound_identity"):
                found[ref].add(digest(link["unbound_variant"]["definition"]))
    return {ref for ref in expected if found[ref] != {expected[ref]}}


def _merge_reused_evidence(
    db,
    pid,
    baseline,
    plan,
    changes,
    *,
    preview=False,
    run_ids=(),
    extra_refs=None,
    excluded_map=None,
):
    from semantica_agent.modules.documents.snapshots import _active

    reused = {
        c.ref
        for c in plan.claims
        if c.destination == "reuse" and (c.unbound_evidence or c.ref in plan.sql_variant_refs)
    }
    if not reused:
        return []
    topics = {
        link["ref"] for ref in reused for link in plan.assets[ref].payload.get("knowledge_refs", [])
    }
    active = {doc_id: version_id for doc_id, version_id, _ in _active(db, pid)}
    run_rows = (
        list(db.scalars(select(Evidence).where(Evidence.run_id.in_(run_ids)))) if run_ids else []
    )
    if excluded_map is None:
        excluded_map = _excluded_by_target(db, run_ids, plan=plan)
    targets_by_ref = defaultdict(set)
    for c in plan.claims:
        if c.ref in reused:
            targets_by_ref[c.ref].add(c.statement.target.casefold())
    targets_by_topic = defaultdict(set)
    for ref in reused:
        for link in plan.assets[ref].payload.get("knowledge_refs", []):
            targets_by_topic[link["ref"]].update(targets_by_ref[ref])
    run_versions = {}
    for row in run_rows:
        if row.anchor.get("doc_id") and row.anchor.get("version_id"):
            run_versions[row.anchor["doc_id"]] = row.anchor["version_id"]
    for c in plan.claims:
        for row in c.sources:
            if row.anchor.get("doc_id") and row.anchor.get("version_id"):
                run_versions[row.anchor["doc_id"]] = row.anchor["version_id"]
    for binding in plan.bindings:
        for span in binding.source_evidence_refs:
            run_versions.setdefault(span.doc_id, span.version_id)
    incoming_versions = {**active, **run_versions}
    paths = {plan.assets[ref].file_path for ref in reused | topics}
    overlays = approved_evidence.successors(db, pid, approved_evidence.approvals(db, pid))
    prior = {}
    for path in sorted(paths):
        file = baseline[path]
        prior.update(approved_evidence.ledger(db, pid, path, file.commit_sha, overlays))
    conflicts = _unbound_conflicts(db, pid, plan, prior)
    if conflicts:
        for claim in plan.claims:
            if claim.ref in conflicts:
                claim.route(
                    "review_blocker", "", "待绑定指标与历史计算依据不一致", code="METRIC_CONFLICT"
                )
                plan.blocked_targets.add(claim.statement.target)
        return None
    has_delta = False
    for binding in plan.bindings:
        if binding.knowledge_ref not in topics:
            continue
        key = (binding.knowledge_ref, binding.section_anchor)
        if key not in prior:
            raise invalid()
        _, sources, section = prior[key]
        if section["content_sha256"] != binding.content_sha256:
            raise invalid()
        topic_excluded = set().union(
            *(excluded_map.get(t, set()) for t in targets_by_topic[binding.knowledge_ref])
        )
        prior_keys = sorted(_span_key(s) for s in sources)
        spans = {
            _span_key(s): SourceSpan(**{k: s[k] for k in SourceSpan.model_fields})
            for s in sources
            if not is_inactive_doc(
                s["doc_id"], s["version_id"], active, incoming_versions, run_versions
            )
            and not is_span_excluded(span_tuple(s), topic_excluded)
        }
        spans.update(
            {
                _span_key(s.model_dump()): s
                for s in binding.source_evidence_refs
                if not is_span_excluded(span_tuple(s), topic_excluded)
            }
        )
        if not spans:
            raise invalid()
        merged_keys = sorted(spans)
        if merged_keys != prior_keys:
            has_delta = True
        binding.source_evidence_refs = [spans[k] for k in merged_keys]
    anchors = {
        a.evidence_id: a.model_dump() for a in _anchors(c for c in plan.claims if c.ref in reused)
    }
    for ref in sorted(reused):
        if (ref, None) not in prior:
            raise invalid()
        ref_excluded = set().union(*(excluded_map.get(t, set()) for t in targets_by_ref[ref]))
        # Filter rows are signed independently of the owning formula. When the
        # whole document was excluded for this target, retire those rows too.
        excluded_versions = {span[:2] for span in ref_excluded} - {
            (s.doc_id, s.version_id) for c in plan.claims if c.ref == ref for s in c.spans()
        }
        prior_ids = set()
        for source in prior[ref, None][1]:
            if isinstance(source, str):
                doc = source.strip().partition("#")[0].partition("@")[0]
                if doc.startswith(("doc_", "doc:")):
                    raise invalid()
                if extra_refs is not None and source not in extra_refs:
                    extra_refs.append(source)
                continue
            if not isinstance(source, dict):
                raise invalid()
            if source.get("source_type") != "zone_a":
                key = digest(ref, source)
                prior_ids.add(key)
                anchors[key] = dict(source, evidence_id=key)
                continue
            if source.get("target_ref") != ref:
                raise invalid()
            span = {k: source[k] for k in SourceSpan.model_fields}
            key = digest(ref, span)
            prior_ids.add(key)
            if (
                (source["doc_id"], source["version_id"]) in excluded_versions
                or is_inactive_doc(
                    source["doc_id"], source["version_id"], active, incoming_versions, run_versions
                )
                or is_span_excluded(span_tuple(source), ref_excluded)
            ):
                continue
            anchors[key] = dict(source, evidence_id=key, excerpt="")
        merged_ids = {k for k, v in anchors.items() if v.get("target_ref") == ref}
        if merged_ids != prior_ids:
            has_delta = True
    if not has_delta and not changes and not preview:
        return []
    changed = {f.file_path for f in changes}
    for path in sorted(paths):
        if path not in changed:
            changes.append(
                BatchFileChangeInput(path, "update", yaml_content=baseline[path].yaml_content)
            )
    return list(anchors.values())


def _freeze_metric_route(link, assets, variant_refs, bound, anchor):
    link.pop("note_identity", None)
    link.pop("physical_identity", None)
    if link["destination"] != "metric" and not (
        link["destination"] == "reuse" and link["target_ref"] in variant_refs
    ):
        return
    metric = assets.get(link["target_ref"])
    link["physical_identity"] = _physical_identity(assets, metric)
    if metric.ref not in variant_refs:
        return
    if link.get("paragraph"):
        topic = bound.get(tuple(link["paragraph"].split("#", 1)))
        if not topic or not any(
            _span_key(s.model_dump()) == _span_key(anchor) for s in topic.source_evidence_refs
        ):
            link.update(paragraph="", paragraph_sha256="", topic_binding_required=False)


def _plan_kind(code: str) -> BlockerKind:
    if code in {"TABLE_POLICY_DENIED", "SOURCE_DENIED"}:
        return "authorization"
    if code in {
        "FIELD_CONFLICT",
        "LOGICAL_FIELD_COLLISION",
        "TABLE_MISMATCH",
        "GRAIN_MISMATCH",
        "BINDING_CONFLICT",
        "MAPPING_AMBIGUOUS",
        "BUSINESS_CONFLICT",
        "RULE_CONFLICT",
        "METRIC_CONFLICT",
        "GRAIN_CONFLICT",
        "VARIANT_CONFLICT",
        "OWNER_CONFLICT",
        "TOPIC_CONFLICT",
        "DRAFT_CONFLICT",
    }:
        return "conflict"
    if code in {
        "DEPENDENCY_BLOCKED",
        "DEPENDENCY_UNPROVEN",
        "DEPENDENCY_AMBIGUOUS",
        "DEPENDENCY_PERIOD",
        "DEPENDENCY_CYCLE",
    }:
        return "dependency"
    return "evidence"


def _block_target(run, plan):
    candidates = [
        c
        for c in plan.claims
        if c.statement.target == run.target and c.destination in ("review_blocker", "conflict")
    ]
    diagnostics = {}
    for claim in candidates:
        diagnostics.update(
            claim.diagnostics or {claim.blocker_code or "RULE_CONFLICT": claim.reason}
        )
    if not diagnostics:
        diagnostics["DEPENDENCY_BLOCKED"] = "关联目标规划未通过"
    priority = {"authorization": 0, "conflict": 1, "evidence": 2, "dependency": 3}
    code = min(diagnostics, key=lambda key: priority[_plan_kind(key)])
    missing = list(
        dict.fromkeys(
            message
            for claim in candidates
            for key, message in claim.diagnostics.items()
            if key.split(":", 1)[0] == "FILTER_CONDITION_MISSING"
        )
    )
    details = {"codes": list(diagnostics)}
    causes = sorted({c.dependency_cause for c in candidates if c.dependency_cause})
    if causes:
        details["dependency_causes"] = causes
    if missing:
        details["missing_conditions"] = missing
    set_run_blocker(
        run,
        kind=_plan_kind(code),
        code=code,
        message="；".join(missing) if code == "FILTER_CONDITION_MISSING" else diagnostics[code],
        details=details,
    )


def _record_routes(db, runs, claims, user_id, plan):
    has_conflict = any(c.destination == "conflict" for c in plan.claims)
    structured_refs = {
        c.ref
        for c in plan.claims
        if c.statement.statement_type == "formula" and structured_evidence(c) is not None
    }
    assets = build_assets(plan.docs, include_yaml=False)
    bound = {(binding.knowledge_ref, binding.section_anchor): binding for binding in plan.bindings}
    topics = [binding.model_dump() for binding in bound.values()]
    manifests = _aggregate_manifests(claims.values(), plan._mapping_lines)
    for run in runs:
        run.version += 1
        rows = db.scalars(select(Evidence).filter_by(run_id=run.run_id, status="MERGED"))
        for row in rows:
            links = []
            pair = row.anchor.get("doc_id"), row.anchor.get("version_id")
            for link in row.rules:
                key = link["fingerprint"]
                c = claims.get((key, pair)) or claims[key]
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
                        topic_binding_required=tuple(c.paragraph.split("#", 1)) in bound,
                        destination=c.destination,
                        target_ref=c.ref,
                        mapping_refs=c.mapping_refs,
                        mapping_identities=_mapping_identities(
                            assets, assets.get(c.ref), c.mapping_refs
                        ),
                        topic_owners=c.topic_owners,
                        paragraph=c.paragraph,
                        paragraph_sha256=c.paragraph_sha256,
                        reason=c.reason,
                        status=status,
                        alternatives=c.other,
                    )
                )
                route = links[-1]
                route.pop("process_paragraphs", None)
                route.pop("process_identity", None)
                if c.statement.statement_type == "process" and c.paragraph:
                    children = plan.process_paragraphs[id(c)]
                    # Keep the singular fields for legacy readers alongside stronger identity.
                    if (
                        len(children) > 1
                        or len(children[0]["heading_path"]) > 1
                        or any(
                            line.lstrip().startswith(
                                ("# ", "## ", "### ", "#### ", "##### ", "###### ")
                            )
                            for line in c.statement.assertion.splitlines()
                        )
                        or sum(
                            s["content_sha256"] == c.paragraph_sha256
                            for s in assets[c.ref].payload["sections"]
                        )
                        > 1
                    ):
                        route["process_paragraphs"] = children
                        route["process_identity"] = digest(c.ref, children, row.anchor)
                route.pop("delivered_facts", None)
                route.pop("note_identities", None)
                if c.destination != "reference" and (
                    c.ref in plan.sql_variant_refs or c.ref in plan.unbound_variant_refs
                ):
                    if c.ref in structured_refs:
                        route["variant_source_identity"] = _variant_source_identity(row, link)
                    route["delivered_facts"] = [
                        fact.model_dump(mode="json") for fact in c.delivered_facts
                    ]
                    route["note_identities"] = _note_identities(assets[c.ref], assets, topics)
                route.pop("aggregate_manifest", None)
                route.pop("shorthand_identity", None)
                if c.ref in manifests:
                    if is_aggregate_shorthand_surface(c.statement):
                        route["shorthand_identity"] = _shorthand_identity(row, route)
                    if c.statement.statement_type == "formula" or "shorthand_identity" in route:
                        route["aggregate_manifest"] = manifests[c.ref]
                route.pop("unbound_variant", None)
                route.pop("unbound_identity", None)
                if c.destination != "reference" and c.ref in plan.unbound_variant_refs:
                    route["unbound_variant"] = c.unbound_evidence
                    route["unbound_identity"] = _unbound_identity(
                        route, assets[c.ref], assets, topics, row.anchor
                    )
                _freeze_metric_route(links[-1], assets, plan.sql_variant_refs, bound, row.anchor)
                if status == "CONFLICTED":
                    row.status = status
                # A business conflict can isolate dependents without a SQL diagnostic.
                # Exclude those runs from the same retry as the conflicting definition.
                if status == "CONFLICTED" or (c.destination == "review_blocker" and has_conflict):
                    _block_target(run, plan)
            row.rules = links
            row.reason = next(link["reason"] for link in links if link["status"] == row.status)
            _record(db, run, row, user_id)
    db.flush()


def _preview(db, run, changes, plan, settings, user_id, reused_anchors=None):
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
                set_run_blocker(
                    run,
                    kind="conflict",
                    code="DRAFT_CONFLICT",
                    message=f"业务分歧 · {path} 与人工稿存在差异，请核对文件后重新分析",
                )
                return None
        else:
            changes.append(
                BatchFileChangeInput(path, f["operation"], yaml_content=f["yaml_content"])
            )
    if (
        run.source == "migration"
        and not run.previous_id
        and not plan.bindings
        and not reused_anchors
        and len(changes) == len(reviewed_files(prior)[0])
    ):
        return None
    return prepare_preview(
        db,
        run,
        settings=settings,
        user_id=user_id,
        changes=changes,
        topic_bindings=plan.bindings,
        extra_anchors=reused_anchors,
    )


_ACTIVE_PHASES = frozenset({"discovered", "queued", "paused"})
_TERMINAL_PHASES = frozenset({"merged", "blocked", "cancelled", "failed", "kept", "superseded"})


def eligible_runs(db, project_id, task_id):
    db.flush()
    siblings = list(
        db.scalars(
            select(Run)
            .filter_by(project_id=project_id, task_id=task_id, source="migration")
            .order_by(Run.target)
            .execution_options(populate_existing=True)
        )
    )
    if any(r.phase in _ACTIVE_PHASES or r.phase not in _TERMINAL_PHASES for r in siblings):
        return []
    return [r for r in siblings if r.phase == "merged" and not r.blocker and not r.proposal_id]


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
        runs = eligible_runs(db, live.project_id, live.task_id)
        if not runs:
            return None
        if any(
            r.frozen != live.frozen
            or r.user_id != live.user_id
            or coverage(db, r.run_id, before_routing=True)["blocked"]
            for r in runs
        ):
            raise invalid()
    quarantine_runs = list(runs)
    while runs:
        offending = []
        result = _materialize(
            db,
            live,
            runs,
            warehouse,
            offending,
            settings,
            user_id,
            quarantine_runs=quarantine_runs,
        )
        if not offending or not warehouse or live.proposal_id:
            return result
        runs = [r for r in runs if r not in offending]
        if runs:
            if db.get(Project, live.project_id) is None:
                return None
            live = runs[0]
    return None


def _record_dropped_filter_lines(dropped, source, target, text):
    from .verified_variant_evidence import verified_filter_lines

    if source.status != "MERGED":
        return
    for link in source.rules:
        if link.get("status") != "MERGED":
            continue
        try:
            rule = parse_statement(link.get("rule"))
        except ValueError:
            continue
        if (
            rule.target == target
            and rule.statement_type in ("filter", "exception", "boundary")
            and semantic_fingerprint(rule) == link.get("fingerprint")
        ):
            dropped.update(verified_filter_lines(Claim(rule, [source]), text))


def _task_lineage(db, project_id, planning_runs):
    # Reanalysis creates a new task. Walk the previous revisions back to the
    # original migration so a failed run with no proposal still reserves its name.
    task_ids, visited = set(), set()
    for peer in planning_runs:
        while peer and peer.project_id == project_id and peer.run_id not in visited:
            visited.add(peer.run_id)
            task_ids.add(peer.task_id)
            peer = db.get(Run, peer.previous_id) if peer.previous_id else None
    return task_ids, visited


def _task_targets(db, project_id, runs):
    yield from (run.target for run in runs)
    task_ids, _ = _task_lineage(db, project_id, runs)
    for (name,) in db.execute(
        select(Run.target).where(
            Run.project_id == project_id, Run.task_id.in_(task_ids), Run.source == "migration"
        )
    ):
        yield name


def _dropped_owners(db, live, planning_runs, texts):
    task_ids, visited = _task_lineage(db, live.project_id, planning_runs)
    active = {r.target.casefold() for r in planning_runs}
    targets = {pair: set() for pair in texts}
    dropped = defaultdict(set)
    siblings = db.execute(
        select(Run, Evidence)
        .outerjoin(Evidence, Evidence.run_id == Run.run_id)
        .where(
            Run.project_id == live.project_id,
            Run.task_id.in_(task_ids),
            Run.source == "migration",
            Run.run_id.not_in(visited),
            Run.phase.in_(_TERMINAL_PHASES),
        )
    )
    rows_list = list(siblings)
    names_by_run = defaultdict(set)
    for run, source in rows_list:
        name = run.target.casefold()
        if name in active:
            continue
        names_by_run[run.run_id].add(name)
        if source is not None:
            for link in source.rules or ():
                raw_rule = link.get("rule")
                if isinstance(raw_rule, dict):
                    label = (raw_rule.get("display_label") or "").strip()
                    if label:
                        names_by_run[run.run_id].add(label.casefold())
    for run, source in rows_list:
        names_for_run = names_by_run.get(run.run_id)
        if not names_for_run:
            continue
        if source is None:
            for names in targets.values():
                names.update(names_for_run)
            continue
        pair = (source.anchor.get("doc_id"), source.anchor.get("version_id"))
        if pair in texts:
            targets[pair].update(names_for_run)
            _record_dropped_filter_lines(dropped[pair], source, run.target, texts[pair])
    return targets, dropped


def _approved_rules(db, project_id, assets):
    """Recover only approved routes that still identify this frozen projection."""
    verified = defaultdict(dict)
    if db is None:
        return verified
    rows = db.execute(
        select(Evidence.rules)
        .join(Run, Evidence.run_id == Run.run_id)
        .join(DistillationProposal, Run.proposal_id == DistillationProposal.proposal_id)
        .where(
            Run.project_id == project_id,
            DistillationProposal.project_id == project_id,
            Run.revision == DistillationProposal.approved_revision,
            DistillationProposal.status == "approved",
            Evidence.status == "MERGED",
        )
    )
    for (links,) in rows:
        for link in links:
            asset = assets.get(link.get("target_ref"))
            if not asset or link.get("status") != "MERGED":
                continue
            try:
                rule = parse_statement(link["rule"])
            except (KeyError, ValueError):
                continue
            if (
                isinstance(rule, Rule)
                and rule.statement_type in ("definition", "formula")
                and semantic_fingerprint(rule) == link.get("fingerprint")
                and link.get("asset_identity") == asset_identity(asset)
                and _public_name(rule) == asset.name
            ):
                verified[asset.ref][link["fingerprint"]] = rule
    return verified


def _asset_scope(asset):
    data = asset.payload
    if asset.kind == "metric":
        return (data.get("description") or "").split("\n")[-1]
    return data.get("scope") or ""


def _published_context(asset, verified):
    data = asset.payload
    raw = _asset_scope(asset)
    scope = _parse_scope(raw)
    if not scope:
        return None
    domain, subject, applicable, start, stop = scope
    if asset.kind == "rule" and (data.get("effective_from"), data.get("effective_to")) != (
        start,
        stop,
    ):
        return None
    if verified:
        if len(verified) != 1:
            return None
        rule = next(iter(verified.values()))
        if _scope(rule) != raw or any(
            key in data and data[key] != getattr(rule, key)
            for key in ("statement_type", "conditions", "exceptions")
        ):
            return None
    else:
        # Native projections can omit these fields. Absence never proves an empty list.
        if data.get("statement_type") not in ("definition", "formula"):
            return None
        try:
            rule = Rule(
                target=asset.name,
                business_domain=domain,
                object=subject,
                applicable_scope=applicable,
                effective_from=start,
                effective_to=stop,
                grain=raw.split(" · ")[-4],
                precision=raw.split(" · ")[-3],
                unit=data.get("unit") or "不适用",
                statement_type=data["statement_type"],
                assertion=data.get("business_formula") or data.get("description"),
                formula=data.get("business_formula"),
                conditions=data["conditions"],
                exceptions=data["exceptions"],
            )
        except (KeyError, ValueError):
            return None
    return rule.model_copy(
        update={"conditions": [*rule.conditions, *data.get("required_filters", [])]}
    )


def _dependency_index(assets):
    index = defaultdict(list)
    for asset in assets.values():
        if asset.kind in ("rule", "metric", "pending_metric"):
            for alias in _aliases(asset):
                index[_norm_operand(alias)].append(asset)
    return index


def _component_role(dep, source, lines, *, rule=None):
    excerpt = _original(source, lines).strip()
    if dep.statement_type != "definition" or not excerpt:
        return False
    child = re.escape(dep.target)
    role = r"(?:业务角色|角色|组件说明|组成项说明)\s*(?:是|为|[:：])\s*[^\s,，;；。|][^,，;；。|]*"
    # An additional membership clause must state its subject. Its exact identities
    # are checked against the parent and component by _denies_membership.
    clause = r"\w+(?:不再|不)?(?:是|为|属于|包含|包括|构成|计入|纳入|排除)\w+"
    declaration = rf"{role}(?:[,，;；。]\s*{clause})*[。.]?"
    if (
        re.fullmatch(rf"{child}\s*(?:的)?\s*{declaration}", excerpt)
        and dep.assertion.strip() == excerpt
    ):
        return True
    if not excerpt.startswith("|") or "\n" in excerpt:
        return False
    full_line = (
        lines[source.anchor["start_line"] - 1].strip()
        if lines
        and source.anchor.get("start_line") == source.anchor.get("end_line")
        and 1 <= source.anchor["start_line"] <= len(lines)
        else excerpt
    )
    if "|" in full_line and full_line != excerpt.strip():
        return False

    def cells(line):
        return [c.strip() for c in line.strip().removeprefix("|").removesuffix("|").split("|")]

    row = cells(excerpt)
    assertion = dep.assertion.strip()
    if len(row) < 2:
        return False
    if row[0] != dep.target:
        if not row[0].startswith(f"[{dep.target}](") or not row[0].endswith(")"):
            return False
        link = project_public_prose(row[0], source_text=excerpt, strict_sql=False)
        if not link or link.text != dep.target or len(link.removed_destinations) != 1:
            return False
    if len(row) == 2 and assertion in (excerpt, row[1]) and re.fullmatch(declaration, row[1]):
        return True
    # A role may be named by the table header instead of repeated in each row.
    first = source.anchor["start_line"] - 1
    while first and lines[first - 1].lstrip().startswith("|"):
        first -= 1
    if first + 2 > source.anchor["start_line"] - 1:
        return False
    header, separator = map(cells, lines[first : first + 2])
    if not (
        len(header) == len(separator) == len(row)
        and all(re.fullmatch(r":?-{3,}:?", cell) for cell in separator)
        and header[0] in {"组件", "组成项", "组成部分", "子项", "component"}
    ):
        return False
    role_label = (
        r"(?:业务角色|组合角色|组件角色|角色|组件说明|组成项说明|核心定位|定位|说明|role|description)"
    )
    roles = [i for i, title in enumerate(header[1:], 1) if re.fullmatch(role_label, title, re.I)]
    if len(roles) != 1:
        return False
    cell = row[roles[0]]
    if not cell or (rule and _denies_membership(rule, dep, cell, implicit_child=True)):
        return False
    if len(row) == 3:
        identifier = 2 if roles[0] == 1 else 1
        if not re.fullmatch(r"场景\s*ID|标识|编号|编码|代码|id|code", header[identifier], re.I):
            return False
        if not re.fullmatch(r"[A-Za-z0-9]+(?:[._-][A-Za-z0-9]+)*", row[identifier]):
            return False
    # Only the authenticated first-cell link may lose its Markdown wrapper.
    # Keep the identifier, role, delimiters and spacing byte-for-byte.
    if (
        len(row) == 3
        and source.anchor["start_line"] == source.anchor["end_line"]
        and row[0] != dep.target
        and assertion == excerpt.replace(row[0], dep.target, 1)
    ):
        return True
    return assertion in (excerpt, cell, f"{dep.target}：{cell}") or bool(
        re.fullmatch(
            rf"(?:{child}\s*的?\s*)?{role_label}\s*(?:是|为|[:：])\s*{re.escape(cell)}",
            assertion,
        )
    )


def _denies_membership(rule, dep, text=None, *, implicit_child=False):
    parent, child = re.escape(rule.target), re.escape(dep.target)
    subject = rf"(?:{child})?" if implicit_child else child
    negative = (
        rf"(?<!\w)(?:{subject}(?:并)?(?:不(?:再)?(?:是|为|属于|构成|计入|纳入)|非|排除于?|独立于){parent}"
        rf"|{parent}(?:并)?(?:不(?:再)?(?:包含|包括)|排除){child})"
        rf"(?:的?(?:组成部分|组成项|组件|子项))?(?!\w)"
    )
    raw = text or dep.assertion
    return any(
        re.search(negative, re.sub(r"[ \t]+", "", candidate)) is not None
        for candidate in (raw, project_markdown(raw))
    )


def _active_together(rule, dep):
    return overlaps(rule.effective_from, rule.effective_to, dep.effective_from, dep.effective_to)


def _compatible(rule, dep, *, composite=False, shared_role=False):
    if not covers_reference(rule, dep):
        return False
    if not composite:
        return _context(rule)[1:] == _context(dep)[1:]
    if rule.business_domain != dep.business_domain:
        return False
    # Only whole, affirmative declarations in verified fields establish membership.
    # A mention, a shared generic scope or an operand name alone is insufficient.
    parent = re.escape(rule.target)
    child = re.escape(dep.target)
    membership = rf"{parent}的(?:组成部分|组成项|组件|子项)"
    if _denies_membership(rule, dep, implicit_child=dep.target != rule.target):
        return False
    return bool(
        _context(rule)[1:] == _context(dep)[1:]
        or shared_role
        or re.fullmatch(rf"{child}(?:是|为|属于){membership}[。.]?", dep.assertion)
        or re.fullmatch(membership, dep.applicable_scope)
        or re.fullmatch(membership, dep.object)
        or (
            rule.applicable_scope == dep.applicable_scope
            and re.fullmatch(rf"{parent}的(?:组成|构成|组合)", rule.applicable_scope)
        )
    )


def _composition_names(text):
    # Commas also separate ordinary prose clauses. A list separator, an
    # explicit summary or a list of individual symbols establishes enumeration.
    body = text.strip().rstrip("。.")
    summary = re.search(rf"\s+(?:([一二三四五六七八九十百两]+|\d+)项)?{_SUMMARY_VERB}$", body)
    if summary:
        body = body[: summary.start()]
    parts = [part.strip() for part in re.split(r"[,，、]", body)]
    if len(parts) < 2 or (
        "、" not in body
        and not summary
        and not all(re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*|\w", part) for part in parts)
    ):
        return set()
    if summary and (count := summary[1]):
        numerals = "零一二三四五六七八九十"
        expected = {str(len(parts))}
        if len(parts) < len(numerals):
            expected.add(numerals[len(parts)])
        if count.replace("两", "二") not in expected:
            return None
    if any(not re.fullmatch(r"[^\W\d]\w*", part) for part in parts):
        return None
    names = frozenset(_norm_operand(part) for part in parts)
    return names if len(names) == len(parts) else None


def _symbolic_operands(text):
    if "`" in text:
        return set()
    return {
        name
        for name in _operands(text, isolating=True)
        if not re.fullmatch(r"(?:\d+(?:\.\d*)?|\.\d+)(?:e\d*)?", name)
    }


def _formula_dependencies(
    rules,
    task_targets,
    docs,
    *,
    reviewed_assets=None,
    routed_refs=None,
    unsigned_reuse=(),
    unsigned_routes=(),
    route_sources=None,
    document_lines=None,
    db=None,
    project_id=None,
):
    """Resolve merged originals only. Failed task targets reserve their names on retries."""

    @cache
    def target_index():
        # Process-only and physical SQL approvals need no task ancestry query.
        index = defaultdict(set)
        for target in task_targets:
            index[_norm_operand(target)].add(target)
        return index

    def denies(rule, dep):
        implicit = dep.target != rule.target
        if _denies_membership(rule, dep, implicit_child=implicit):
            return True
        if not route_sources or not document_lines:
            return False
        for source in route_sources.get(semantic_fingerprint(dep), ()):
            pair = source.anchor.get("doc_id"), source.anchor.get("version_id")
            if (
                source.anchor.get("start_offset") is None
                and source.anchor.get("end_offset") is None
                and source.fingerprint == evidence_fingerprint(source.anchor, dep.assertion)
            ):
                continue
            if all(pair) and source.anchor.get("project_id") == project_id:
                lines = document_lines(pair)
                excerpt = _original(source, lines)
                if lines and excerpt and source.anchor["start_line"] == source.anchor["end_line"]:
                    # A signed cell or partial span cannot hide another cell's denial.
                    line = lines[source.anchor["start_line"] - 1]
                    if line.lstrip().startswith("|"):
                        excerpt = line
                if _denies_membership(rule, dep, excerpt, implicit_child=implicit):
                    return True
        return False

    def compatible(rule, dep, *, composite):
        if _compatible(rule, dep, composite=composite):
            return True
        if not composite or not route_sources or not document_lines:
            return False
        for source in route_sources.get(semantic_fingerprint(dep), ()):
            pair = source.anchor.get("doc_id"), source.anchor.get("version_id")
            if not all(pair):
                continue
            lines = document_lines(pair)
            if source.anchor.get("project_id") != project_id or not _component_role(
                dep, source, lines, rule=rule
            ):
                continue
            for parent in route_sources.get(semantic_fingerprint(rule), ()):
                if (
                    parent.anchor.get("project_id") == project_id
                    and (parent.anchor.get("doc_id"), parent.anchor.get("version_id")) == pair
                    and rule.formula in _original(parent, lines)
                ):
                    return _compatible(rule, dep, composite=True, shared_role=True)
        return False

    def reference_names(rule, *, published=False):
        analysis = analyze_business_formula(rule)
        if analysis.kind == FormulaClass.INVALID and "${" in _norm_operand(rule.formula or ""):
            return None
        names = {_norm_operand(n) for n, kind in analysis.occurrences() if kind == "explicit"}
        if analysis.kind == FormulaClass.BUSINESS_COMPOSITION:
            return _composition_names(rule.formula)
        if rule.formula and analysis.kind == FormulaClass.ARITHMETIC:
            operands = _symbolic_operands(rule.formula)
            # A published expression alone does not establish new component
            # edges. Preserve explicit references and task-local cycle checks.
            if not published and len(operands) >= 2:
                names.update(operands)
            else:
                names.update(operands & target_index().keys())
        return frozenset(names)

    definitions = defaultdict(list)
    requests = []
    blocked = set()
    routed_refs = routed_refs or {}
    routed = defaultdict(list)
    for rule in rules:
        if not isinstance(rule, Rule):
            continue
        if rule.statement_type in ("definition", "formula"):
            definitions[rule.target].append(rule)
        if routed_refs:
            for ref in routed_refs.get(semantic_fingerprint(rule), ()):
                routed[ref].append(rule)
        if rule.formula:
            names = reference_names(rule)
            if names is None:
                blocked.add(rule.target)
            elif names:
                requests.append((rule.target, rule, names))

    if not requests and reviewed_assets is None:
        return blocked
    baseline = build_assets(docs, include_yaml=False) if docs else {}
    reviewed = _dependency_index(reviewed_assets or {})
    for ref, asset in (reviewed_assets or {}).items():
        text = asset.payload.get("business_formula") or ""
        if not text or (ref in baseline and baseline[ref].payload == asset.payload):
            continue
        # An added formula needs its own verified context, even in a draft whose
        # original evidence only contained bare operands.
        owners = [r for r in routed.get(ref, ()) if r.statement_type == "formula"]
        if not owners:
            operands = _symbolic_operands(text)
            if (
                "${" not in _norm_operand(text)
                and _composition_names(text) == set()
                and len(operands) < 2
                and not (operands & target_index().keys())
            ):
                continue
            owner = _published_context(asset, {})
            if not owner:
                blocked.add(asset.name)
                continue
            owners = [owner]
        for owner in owners:
            if owner.formula == text and owner in routed.get(ref, ()):
                continue
            evaluated = owner.model_copy(update={"formula": text})
            names = reference_names(evaluated)
            if names is None:
                blocked.add(owner.target)
            elif names:
                requests.append((owner.target, evaluated, names))
    if not requests:
        return blocked

    targets = target_index()
    published = _dependency_index(baseline)
    verified = {}
    if (unsigned_reuse and baseline) or any(
        name in published and name not in targets for _, _, names in requests for name in names
    ):
        verified = _approved_rules(db, project_id, baseline)
    contexts = {}

    def verified_route(rule, asset):
        key = semantic_fingerprint(rule)
        kinds = ("rule",) if rule.statement_type == "definition" else ("metric", "pending_metric")
        return (
            asset.name == _public_name(rule)
            and asset.payload.get("display_name", asset.name) == asset.name
            and _asset_scope(asset) == _scope(rule)
            and asset.kind in kinds
            and (key, asset.ref) not in unsigned_routes
            and (
                (key, asset.ref) not in unsigned_reuse
                or (
                    asset.ref in baseline
                    and key in verified.get(asset.ref, {})
                    and baseline[asset.ref].payload == asset.payload
                )
            )
        )

    def parent_asset(node, rule):
        key = semantic_fingerprint(rule)
        if isinstance(node, tuple):
            ref = node[0]
            if key not in verified.get(ref, {}):
                return None
            asset = baseline[ref]
        else:
            refs = routed_refs.get(key, ())
            if len(refs) != 1:
                return None
            asset = reviewed_assets.get(next(iter(refs)))
        return asset if asset and verified_route(rule, asset) else None

    def candidates(index, name, rule, composite, *, selected=None, expected=()):
        for asset in index[name]:
            scope = _parse_scope(_asset_scope(asset))
            if selected is not None and composite:
                # Compare every rival with the selected component's context and active period.
                # Missing provenance cannot disambiguate a second otherwise matching asset.
                if scope and (
                    scope[:3] != _context(selected)[1:]
                    or not overlaps(rule.effective_from, rule.effective_to, scope[3], scope[4])
                ):
                    continue
                if asset.ref not in expected:
                    yield asset, None
                    continue
            if index is reviewed and routed.get(asset.ref):
                for dep in routed[asset.ref]:
                    if dep.statement_type not in ("definition", "formula"):
                        continue
                    if composite and not verified_route(dep, asset):
                        continue
                    if _context(rule)[1:] != _context(dep)[1:]:
                        if not composite:
                            continue
                    elif scope and scope[:3] != _context(rule)[1:]:
                        continue
                    if compatible(rule, dep, composite=composite):
                        yield asset, dep
                continue
            # A projection alone cannot attest a cross-context relationship.
            explicit = composite and bool(verified.get(asset.ref))
            if scope and scope[:3] != _context(rule)[1:] and not explicit:
                continue
            if asset.ref not in contexts:
                contexts[asset.ref] = _published_context(asset, verified.get(asset.ref))
            dep = contexts[asset.ref]
            if dep and explicit and _context(rule)[1:] != _context(dep)[1:]:
                if not verified_route(dep, asset):
                    yield asset, None
                    continue
            # Unknown provenance cannot disambiguate two otherwise matching names.
            if not dep or _compatible(rule, dep, composite=explicit):
                yield asset, dep

    def queue_published(child, original, dep):
        # Inspect both approved evidence, public expression, and recorded metric edges.
        for text in {dep.formula if dep else None, original.payload.get("business_formula")}:
            if not text:
                continue
            has_explicit = "${" in _norm_operand(text)
            if dep is None:
                operands = _symbolic_operands(text)
                if has_explicit or (operands & targets.keys()):
                    blocked.add(child)
                continue
            nested = reference_names(
                dep.model_copy(update={"formula": text}),
                published=not (
                    verified.get(original.ref)
                    and text == dep.formula
                    and bool(original.payload.get("depends_on_metrics"))
                ),
            )
            if nested is None or (has_explicit and not nested):
                blocked.add(child)
            elif nested:
                requests.append((child, dep, nested))
        for dep_ref in original.payload.get("depends_on_metrics") or ():
            dep_asset = baseline.get(dep_ref)
            if dep_asset is None:
                blocked.add(child)
                continue
            dep_node = (dep_ref,)
            graph.add(child, dep_node)
            if dep_node not in visited:
                visited.add(dep_node)
                if dep_ref not in contexts:
                    contexts[dep_ref] = _published_context(dep_asset, verified.get(dep_ref))
                queue_published(dep_node, dep_asset, contexts[dep_ref])

    graph = TopologicalSorter()
    roots = {node for node, _, _ in requests}
    visited = set()
    while requests:
        node, rule, names = requests.pop()
        graph.add(node)
        recorded = (
            baseline[node[0]].payload.get("depends_on_metrics") if isinstance(node, tuple) else None
        )
        parent = None
        metric_edges = set()
        cross_context = False
        # Requests already contain the full frozen set from the verified formula.
        composite = len(names) > 1 and analyze_business_formula(rule).kind in (
            FormulaClass.ARITHMETIC,
            FormulaClass.BUSINESS_COMPOSITION,
        )
        if composite and (reviewed_assets is not None or isinstance(node, tuple)):
            parent = parent_asset(node, rule)
            if parent is None:
                blocked.add(node)
                continue
        for name in names:
            if name in targets:
                if len(targets[name]) != 1:
                    blocked.add(node)
                    continue
                choices = definitions[next(iter(targets[name]))]
                matches = [dep for dep in choices if compatible(rule, dep, composite=composite)]
                if len(matches) != 1 or (
                    composite
                    and any(
                        dep.business_domain == rule.business_domain
                        and _active_together(rule, dep)
                        and (
                            denies(rule, dep)
                            or (dep is not matches[0] and _context(dep) == _context(matches[0]))
                        )
                        for dep in choices
                    )
                ):
                    blocked.add(node)
                    continue
                dep = matches[0]
                graph.add(node, dep.target)
                if recorded and dep.statement_type == "formula":
                    if not any(a.ref in recorded for a in published[name]):
                        blocked.add(node)
                if reviewed_assets is None:
                    continue
                expected = routed_refs.get(semantic_fingerprint(dep), set())
                if (
                    recorded
                    and dep.statement_type == "formula"
                    and not expected.intersection(recorded)
                ):
                    blocked.add(node)
            else:
                matches = list(candidates(published, name, rule, composite))
                if len(matches) != 1 or matches[0][1] is None:
                    blocked.add(node)
                    continue
                original, dep = matches[0]
                expected = {original.ref}
                if composite and any(
                    other.ref != original.ref
                    for other, _ in candidates(
                        published, name, rule, composite, selected=dep, expected=expected
                    )
                ):
                    blocked.add(node)
                    continue
                if recorded and original.kind != "rule" and original.ref not in recorded:
                    blocked.add(node)
                child = (original.ref,)
                graph.add(node, child)
                if child not in visited:
                    visited.add(child)
                    queue_published(child, original, dep)
            if reviewed_assets is not None:
                current = [
                    asset
                    for asset, _ in candidates(
                        reviewed, name, rule, composite, selected=dep, expected=expected
                    )
                ]
                if (
                    len(current) != 1
                    or expected != {current[0].ref}
                    or (name not in targets and current[0].payload != original.payload)
                ):
                    blocked.add(node)
                    continue
            if _context(rule)[1:] != _context(dep)[1:]:
                cross_context = True
            if dep.statement_type == "formula":
                metric_edges.update(expected)
        if (
            parent
            and cross_context
            and (reviewed_assets is not None or not names.intersection(targets))
        ):
            edges = parent.payload.get("depends_on_metrics") or ()
            if len(edges) != len(metric_edges) or set(edges) != metric_edges:
                blocked.add(node)

    # Drain independent components even in the presence of cycles. A failed
    # vertex is never marked done, so its transitive consumers remain blocked.
    try:
        graph.prepare()
    except CycleError:
        pass
    resolved = set()
    while ready := graph.get_ready():
        for name in ready:
            if name not in blocked:
                graph.done(name)
                resolved.add(name)
    return (roots - resolved) | {name for name in blocked if isinstance(name, str)}


def _physical_failures(assets, physical, claims, runs):
    """Resolve the entire failure set before writing any run blockers."""
    failed = {ref for ref in physical if ref not in assets or not assets[ref].sql_eligible}
    if not failed:
        return []
    owners = defaultdict(set)
    for claim in claims:
        for ref in (claim.ref, *claim.mapping_refs):
            owners[ref].add(claim.statement.target)
    affected = failed | (downstream(assets, failed) & owners.keys())
    if any(len(owners[ref]) != 1 for ref in affected):
        raise invalid()
    targets = {target for ref in affected for target in owners[ref]}
    peers = [peer for peer in runs if peer.target in targets]
    if len(peers) != len(targets) or {peer.target for peer in peers} != targets:
        raise invalid()
    # Ledger issues may contain raw column names. Only expose a fixed diagnostic.
    incompatible = {
        target
        for ref in failed
        if ref in assets and assets[ref].status == "incompatible"
        for target in owners[ref]
    }
    return [
        (
            peer,
            "冻结快照的 B1 字段类型或绑定不兼容"
            if peer.target in incompatible
            else "冻结快照中的映射或指标未通过物理校验，请核对粒度及依赖",
        )
        for peer in peers
    ]


def _materialize(db, live, runs, warehouse, offending, settings, user_id, *, quarantine_runs=None):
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
                set_run_blocker(
                    live,
                    kind="stale",
                    code="PEER_BASELINE_CHANGED",
                    message="同提案其他目标的冻结版本已变化，请重建完整迁移任务",
                )
                return None
            planning_runs.append(peer)
    claims = _claims(db, planning_runs)
    baseline = _load_baseline_file_records(db, live.project_id)
    docs = {path: row.structured_doc for path, row in baseline.items()}
    texts, lines = {}, {}
    if warehouse:
        texts, lines = _document_texts(db, live.project_id, claims)
    if warehouse and live.source == "migration":
        targets = _task_targets(db, live.project_id, planning_runs)
        published = live.frozen.get("published_c_commit", live.frozen["base_c_commit"])
        blocked = _formula_dependencies(
            (c.statement for c in claims.values()),
            targets,
            docs if published == live.frozen["base_c_commit"] else {},
            route_sources={key: c.sources for key, c in claims.items()},
            document_lines=cache(lambda pair: texts.get(pair, "").splitlines()),
            db=db,
            project_id=live.project_id,
        )
        if blocked:
            # A preview may inspect other approved runs but must never mutate them.
            for peer in runs:
                if peer.target in blocked or live.proposal_id:
                    set_run_blocker(
                        peer,
                        kind="dependency",
                        code="UNRESOLVED_REFERENCE",
                        message="公式依赖缺失、存在歧义或循环，请核对已核实的适用口径",
                    )
                    peer.version += 1
                    peer.updated_at = _utc_now()
                    offending.append(peer)
            return None
    catalog = None
    if warehouse and live.frozen.get("b_snapshot_ref") is not None:
        try:
            catalog = PinnedZoneBCatalog.from_session(
                db,
                live.project_id,
                live.frozen["b_snapshot_ref"],
                actor_user_id=user_id,
                grain_permission="distill:manage",
            )
        except ValueError:
            raise invalid() from None
    dropped_doc_targets, dropped_filter_lines = {}, {}
    if warehouse:
        dropped_doc_targets, dropped_filter_lines = _dropped_owners(db, live, planning_runs, texts)
        claims = _separate_variants(claims, texts)
    planning_run_ids = [r.run_id for r in planning_runs]
    from .synthesis_router import _run_restricted

    try:
        restricted = _run_restricted(db, planning_run_ids, catalog=catalog)
    except (AppError, ValueError, TypeError, KeyError):
        set_run_blocker(
            live,
            kind="technical",
            code="INVALID_RESTRICTIONS",
            message="受限标识记录无效，请重新分析",
        )
        return None
    claims_by_target: dict[str, list] = defaultdict(list)
    for claim in claims.values():
        claims_by_target[claim.statement.target].append(claim)
    public_labels = {}
    for peer_run in planning_runs:
        normalized_target = _norm_text(peer_run.target)
        needs_label = _restricted(normalized_target, restricted) or bool(
            validate_public_content(normalized_target, restricted_identifiers=restricted)
        )
        peer_claims = claims_by_target.get(peer_run.target, ())
        if not needs_label:
            if any(
                claim.statement.display_label is not None
                and str(claim.statement.display_label).strip()
                and (
                    _restricted(claim.statement.display_label, restricted)
                    or not is_safe_public_label(
                        normalized_target,
                        claim.statement.display_label,
                        restricted=restricted,
                        require_distinct=needs_label,
                    )
                )
                for claim in peer_claims
            ):
                set_run_blocker(
                    peer_run,
                    kind="evidence",
                    code="LABEL_UNPROVEN",
                    message="目标显示名称需要人工核对",
                )
                peer_run.version += 1
                peer_run.updated_at = _utc_now()
                offending.append(peer_run)
            continue
        safe_labels = {
            claim.statement.display_label.strip()
            for claim in peer_claims
            if not _restricted(claim.statement.display_label or "", restricted)
            and is_safe_public_label(
                normalized_target,
                claim.statement.display_label,
                restricted=restricted,
                require_distinct=needs_label,
            )
        }
        canonical_label = next(iter(sorted(safe_labels)), None)
        if not canonical_label or any(
            not is_safe_public_label(
                normalized_target,
                claim.statement.display_label,
                restricted=restricted,
                require_distinct=needs_label,
            )
            or claim.statement.display_label.strip() != canonical_label
            for claim in peer_claims
        ):
            set_run_blocker(
                peer_run, kind="evidence", code="LABEL_UNPROVEN", message="目标显示名称需要人工核对"
            )
            peer_run.version += 1
            peer_run.updated_at = _utc_now()
            offending.append(peer_run)
        else:
            public_labels[peer_run.target] = canonical_label
    if offending:
        if warehouse and live.proposal_id and live.previous_id and live not in offending:
            set_run_blocker(
                live,
                kind="dependency",
                code="PEER_LABEL_UNPROVEN",
                message="同提案其他目标的显示名称需要人工核对",
            )
            live.version += 1
            live.updated_at = _utc_now()
        return None
    initial_excluded = _excluded_by_target(db, planning_run_ids)

    draft_ontology = []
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
                draft_ontology.append((file["file_path"], file["structured_doc"]))

    def _build_plan(active_claims, excluded):
        if warehouse and live.source == "migration":
            for claim in active_claims.values():
                if claim.statement.statement_type == "definition":
                    claim.mapping_evidence = receipts_for(
                        claim.sources, semantic_fingerprint(claim.statement)
                    )
        candidate_plan = NativePlan(
            docs,
            list(active_claims.values()),
            warehouse,
            zone_b_catalog=catalog,
            document_texts=texts,
            document_lines=lines,
            excluded_spans=excluded,
            evidence_identifiers=restricted,
            dropped_filter_lines=dropped_filter_lines,
            dropped_doc_targets=dropped_doc_targets,
        )
        for ont_path, ont_doc in draft_ontology:
            candidate_plan.include_draft(ont_path, ont_doc)
        return candidate_plan, candidate_plan.build()

    def _run_build(target_claims, excluded):
        try:
            return _build_plan(target_claims, excluded)
        except ValueError as exc:
            if not warehouse and live.source == "migration" and not isinstance(exc, PlanBlocker):
                raise invalid() from None
            if isinstance(exc, PlanBlocker) and exc.reference_resolution is not None:
                logging.getLogger(__name__).info(
                    "Native reference resolution failed: %s", exc.reference_resolution.value
                )
            failures = [(live, exc)]
            if warehouse and not live.proposal_id and len(runs) > 1:
                matched = []
                if isinstance(exc, PlanBlocker) and exc.target:
                    wanted = exc.target.casefold()
                    matched = [peer for peer in runs if peer.target.casefold() == wanted]
                    if not matched:
                        matched = [
                            peer
                            for peer in runs
                            if any(
                                c.statement.target.casefold() == wanted for c in _claims(db, [peer])
                            )
                        ]
                if matched:
                    failures = [(peer, exc) for peer in matched]
                else:
                    failures = []
                    for peer in runs:
                        single = _claims(db, [peer])
                        if texts:
                            single = _separate_variants(single, texts)
                        try:
                            _build_plan(
                                single,
                                {
                                    peer.target.casefold(): excluded.get(
                                        peer.target.casefold(), set()
                                    )
                                },
                            )
                        except ValueError as error:
                            failures.append((peer, error))
                    if not failures:
                        failures = [(peer, exc) for peer in runs]
            for peer, error in failures:
                if isinstance(error, PlanBlocker):
                    set_run_blocker(
                        peer, kind=_plan_kind(error.code), code=error.code, message=str(error)
                    )
                else:
                    tb = error.__traceback__
                    while tb and tb.tb_next:
                        tb = tb.tb_next
                    logging.getLogger(__name__).warning(
                        "NativePlan build failed with %s for run=%s at %s:%s (%s)",
                        type(error).__name__,
                        peer.run_id,
                        basename(tb.tb_frame.f_code.co_filename) if tb else "unknown",
                        tb.tb_lineno if tb else 0,
                        tb.tb_frame.f_code.co_name if tb else "unknown",
                    )
                    set_run_blocker(
                        peer,
                        kind="technical",
                        code="INVALID_CANDIDATE",
                        message="候选格式错误，需复核原文",
                    )
                peer.version += 1
                peer.updated_at = _utc_now()
                offending.append(peer)
            return None

    built = _run_build(claims, initial_excluded)
    if built is None:
        return None
    plan, changes = built
    final_excluded = _excluded_by_target(db, planning_run_ids, plan=plan)
    if not plan.blocked_targets and any(
        final_excluded.get(t, set()) - initial_excluded.get(t, set()) for t in final_excluded
    ):
        claims = _claims(db, planning_runs)
        if warehouse:
            claims = _separate_variants(claims, texts)
        built = _run_build(claims, final_excluded)
        if built is None:
            return None
        plan, changes = built
        final_excluded = _excluded_by_target(db, planning_run_ids, plan=plan)
    fresh_binding_refs: list[dict] = []
    if not plan.review_blockers:
        _prune_excluded_fresh_bindings(plan, final_excluded)
        fresh_binding_refs = [
            source
            for binding in plan.bindings
            for source in (
                binding["source_evidence_refs"]
                if isinstance(binding, dict)
                else binding.model_dump()["source_evidence_refs"]
            )
        ]
        reused_refs: list[str] = []
        reused_anchors = _merge_reused_evidence(
            db,
            live.project_id,
            baseline,
            plan,
            changes,
            preview=bool(live.proposal_id),
            run_ids=planning_run_ids,
            extra_refs=reused_refs,
            excluded_map=final_excluded,
        )
    if plan.review_blockers or reused_anchors is None:
        blocked_runs = [peer for peer in runs if peer.target in plan.blocked_targets]
        for peer in blocked_runs or runs:
            _block_target(peer, plan)
            peer.version += 1
            peer.updated_at = _utc_now()
            offending.append(peer)
        return None
    fresh = [
        a.model_dump()
        for a in _anchors(
            c
            for c in claims.values()
            if c.destination not in _EXCLUDED_DESTINATIONS or c.mapping_refs or c.topic_owners
        )
    ]
    all_binding_refs = [
        source
        for binding in plan.bindings
        for source in (
            binding["source_evidence_refs"]
            if isinstance(binding, dict)
            else binding.model_dump()["source_evidence_refs"]
        )
    ]
    fresh_remaining = list(fresh_binding_refs)
    reused_binding_refs = []
    for source in all_binding_refs:
        try:
            fresh_remaining.remove(source)
        except ValueError:
            reused_binding_refs.append(source)
    fresh_bindings = [{"source_evidence_refs": fresh_binding_refs}] if fresh_binding_refs else []
    reused_bindings = [{"source_evidence_refs": reused_binding_refs}] if reused_binding_refs else []
    anchors = [*fresh, *reused_anchors]
    closed = publication_closed(db, planning_runs, anchors, plan.bindings, reused_refs)
    retained_overlap = (
        quarantine_overlap_run_ids(
            db,
            planning_runs,
            fresh,
            fresh_bindings,
            reused_refs,
            claims=claims,
            reused_anchors=reused_anchors,
            reused_bindings=reused_bindings,
            quarantine_runs=quarantine_runs,
        )
        if closed and quarantine_runs and len(quarantine_runs) > len(planning_runs)
        else set()
    )
    if not closed or retained_overlap:
        blocked_peers = runs
        if warehouse and not live.proposal_id and len(runs) > 1:
            overlap_ids = retained_overlap or quarantine_overlap_run_ids(
                db,
                planning_runs,
                fresh,
                fresh_bindings,
                reused_refs,
                claims=claims,
                reused_anchors=reused_anchors,
                reused_bindings=reused_bindings,
                quarantine_runs=quarantine_runs or planning_runs,
            )
            blocked_peers = [peer for peer in runs if peer.run_id in overlap_ids] or list(runs)
        for peer in blocked_peers:
            set_run_blocker(
                peer,
                kind="technical",
                code="QUARANTINE_OVERLAP",
                message="隔离来源与提案证据重叠，请重新分析",
            )
            peer.version += 1
            peer.updated_at = _utc_now()
        if len(blocked_peers) < len(runs):
            # No routes or proposals have been written. Rebuild from surviving runs.
            offending.extend(blocked_peers)
        return None
    project = db.get(Project, live.project_id)
    if plan.physical:
        if catalog is None:
            raise invalid()
        assets = analyze(
            db,
            project,
            plan.docs,
            live.frozen["b_snapshot_ref"],
            current_tree=False,
            include_yaml=False,
            actor_user_id=user_id,
            grain_permission="distill:manage",
        )
        failures = _physical_failures(assets, plan.physical, claims.values(), runs)
        if failures:
            if not warehouse or live.proposal_id:
                raise invalid()
            for peer, message in failures:
                set_run_blocker(peer, kind="evidence", code="PHYSICAL_INELIGIBLE", message=message)
                peer.version += 1
                peer.updated_at = _utc_now()
                offending.append(peer)
            return None
    if len(runs) > 1:
        with db.begin_nested() as routes:
            _record_routes(db, runs, claims, user_id, plan)
            conflicts = [peer for peer in runs if peer.blocker]
            if 0 < len(conflicts) < len(runs):
                routes.rollback()
        if 0 < len(conflicts) < len(runs):
            for peer in conflicts:
                _block_target(peer, plan)
                peer.version += 1
                peer.updated_at = _utc_now()
                offending.append(peer)
            return None
    else:
        _record_routes(db, runs, claims, user_id, plan)
    if (
        len(planning_runs) > 1
        and live.proposal_id
        and any(c.destination == "conflict" for c in claims.values())
    ):
        set_run_blocker(
            live,
            kind="conflict",
            code="RULE_CONFLICT",
            message="业务分歧 · 关联目标仍有未核实的口径",
        )
        return None
    if any(r.blocker for r in runs):
        return None
    actor = resolve_job_actor(db, user_id=user_id, job_id=live.run_id, project_id=live.project_id)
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
    if live.proposal_id:
        return _preview(db, live, changes, plan, settings, user_id, reused_anchors=reused_anchors)
    result = validate_candidate(db, live, user_id=user_id, settings=settings, changes=changes)
    files = [asdict(f) for f in result.prepared_files]
    bases, manifest, impact = result.base_commits, result.manifest_sha256, result.impact_summary
    freeze_topics(db, live.project_id, files, impact, plan.bindings, 1)
    pending = quarantined_items(
        db, planning_runs, restricted=restricted, public_labels=public_labels
    )
    summary = (
        f"跨篇迁移（已核验入稿，隔离 {len(pending)} 条待核实来源）"
        if pending
        else "跨篇迁移，待人工核对"
    )
    if reused_anchors and not impact["changed_keys"]:
        duplicate = approved_evidence.freeze(
            db, project, actor, files, impact, anchors, reused_refs, [], plan.bindings
        )
        if duplicate:
            return None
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
            DistillationRevision.manifest_sha256 == manifest,
        )
    )
    for proposal, revision in prior:
        previous = verify_review_evidence(revision)
        rev_items = json.loads(revision.evidence_items_json)
        manual_ids = {
            s["source_id"]
            for s in previous.get("merged_sources") or ()
            if s.get("source") == "manual" and s.get("source_id")
        }
        comparable_items = (
            [item for item in rev_items if item.get("evidence_id") not in manual_ids]
            if manual_ids
            else rev_items
        )
        if (
            comparable_items != anchors
            or json.loads(revision.evidence_refs_json) != reused_refs
            or json.loads(revision.pending_items_json) != pending
        ):
            continue
        if previous.get("topic_evidence") != impact.get("topic_evidence"):
            continue
        for peer in runs:
            peer.proposal_id = proposal.proposal_id
            peer.revision = proposal.current_revision
        db.flush()
        if proposal.current_revision == 1 and proposal.status == "pending_review":
            if _maybe_auto_approve_in_session(
                db,
                project=project,
                actor=actor,
                proposal_id=proposal.proposal_id,
                request_id=live.run_id,
                settings=settings,
                ts=_utc_now(),
            ):
                proposal.summary = "跨篇迁移，已自动通过"
                db.flush()
        return None
    topic_claim = next((c for c in claims.values() if c.destination == "topic"), None)
    first_claim = next(iter(claims.values()), None)
    candidate_title = (
        _public_name(topic_claim.statement)
        if topic_claim is not None
        else (_public_name(first_claim.statement) if first_claim is not None else runs[0].target)
    )
    title = (
        candidate_title
        if candidate_title
        and not _restricted(candidate_title, restricted)
        and not validate_public_content(candidate_title, restricted_identifiers=restricted)
        else "待核实业务名称"
    )
    item = _create_frozen_proposal_record(
        db,
        project=project,
        actor=actor,
        request_id=live.run_id,
        ts=_utc_now(),
        source="migration",
        title=title,
        summary=summary,
        prepared_files=files,
        base_commits=bases,
        manifest_sha256=manifest,
        impact_summary=impact,
        evidence_refs=reused_refs,
        evidence_items=anchors,
        pending_items=pending,
        conflicts=[],
        field_pairs=plan.field_pairs,
        ambiguities=[],
        clarifications={},
        decision_rationale="",
    )
    for peer in runs:
        peer.proposal_id = item.proposal_id
        peer.revision = item.current_revision
    db.flush()
    approved = _maybe_auto_approve_in_session(
        db,
        project=project,
        actor=actor,
        proposal_id=item.proposal_id,
        request_id=live.run_id,
        settings=settings,
        ts=_utc_now(),
    )
    proposal_row = db.get(DistillationProposal, item.proposal_id)
    if approved and proposal_row is not None:
        proposal_row.summary = "跨篇迁移，已自动通过"
        db.flush()
    if proposal_row is None:
        return item
    return _build_proposal_detail(db, proposal_row, viewer=actor)
