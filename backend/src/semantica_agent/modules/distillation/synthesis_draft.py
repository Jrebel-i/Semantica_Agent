"""Materialize one task's verified native changes in the fenced worker transaction."""

import json
from collections import defaultdict
from copy import deepcopy
from dataclasses import asdict

from sqlalchemy import select, tuple_

from semantica_agent.modules.documents.models import ZoneADocumentVersion
from semantica_agent.modules.iam.usecases import _utc_now, resolve_job_actor
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.semantics.batch_validator import BatchFileChangeInput, manifest_digest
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
from .sql_variant_admission import PinnedZoneBCatalog
from .sql_variant_plan import document_variants, source_pairs
from .statement_identity import asset_identity
from .synthesis_candidate import validate_candidate
from .synthesis_preview import current_runs, prepare_preview
from .topic_evidence import SourceSpan, freeze_topics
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


def _span_key(anchor):
    return tuple(anchor[k] for k in SourceSpan.model_fields)


def _note_identity(topic):
    return digest(
        topic["knowledge_ref"],
        topic["content_sha256"],
        sorted(_span_key(s) for s in topic["source_evidence_refs"]),
    )


def _unbound_identity(link, asset, assets, topics, anchor):
    ref, _, section = link["paragraph"].partition("#")
    topic = assets.get(ref)
    if (
        not asset
        or asset.kind != "pending_metric"
        or not topic
        or topic.kind != "knowledge"
        or asset.payload.get("knowledge_refs") != [dict(ref=ref, purpose="explanation")]
        or link["fingerprint"] != semantic_fingerprint(parse_statement(link["rule"]))
    ):
        raise invalid()
    sections = {s["section_anchor"]: s["content_sha256"] for s in topic.payload["sections"]}
    bindings = {t["section_anchor"]: t for t in topics if t["knowledge_ref"] == ref}
    if sections.get(section) != link["paragraph_sha256"]:
        raise invalid()
    if link["destination"] != "reuse":
        if sections.keys() != bindings.keys() or any(
            t.get("needs_rebind") or t["content_sha256"] != sections[key]
            for key, t in bindings.items()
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
    physical_refs = set()
    for row in db.scalars(
        select(Evidence).where(
            Evidence.run_id.in_([r.run_id for r in runs]), Evidence.status == "MERGED"
        )
    ):
        for link in row.rules:
            destination = link.get("destination")
            if destination == "review_blocker":
                raise invalid()
            asset = assets.get(link.get("target_ref"))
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
                if not link.get("unbound_variant") or link.get(
                    "unbound_identity"
                ) != _unbound_identity(link, asset, assets, topics, row.anchor):
                    raise invalid()
            elif destination in ("skip", "unassigned"):
                continue
            if not asset or asset_identity(asset) != link.get("asset_identity"):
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
    if physical_refs and revision.b_snapshot_ref:
        project = db.get(Project, proposal.project_id)
        if project.project_type == "warehouse":
            analyzed = analyze(
                db, project, docs, revision.b_snapshot_ref, current_tree=False, include_yaml=False
            )
            if any(ref not in analyzed or not analyzed[ref].sql_eligible for ref in physical_refs):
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
                if "|" in line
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
        for pair in source_pairs(claim):
            documents[pair].append(claim)
    variants = set()
    for pair, group in documents.items():
        candidates, peers = document_variants(group, texts[pair], {}, {})
        for candidate in candidates:
            peers.extend([candidate.claim, *candidate.peers])
        variants.update((semantic_fingerprint(c.statement), pair) for c in peers)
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
    for c in claims:
        for span in c.spans():
            yield EvidenceAnchorInput(
                evidence_id=digest(c.ref, span.model_dump()), target_ref=c.ref, **span.model_dump()
            )


def _freeze_metric_route(link, assets, variant_refs, bound, anchor):
    link.pop("note_identity", None)
    link.pop("physical_identity", None)
    if link["destination"] != "metric":
        return
    metric = assets.get(link["target_ref"])
    link["physical_identity"] = _physical_identity(assets, metric)
    if metric.ref not in variant_refs:
        return
    for knowledge in metric.payload.get("knowledge_refs", []):
        if topic := bound.get((knowledge["ref"], "p1")):
            link["note_identity"] = _note_identity(topic.model_dump())
            if not any(
                _span_key(s.model_dump()) == _span_key(anchor) for s in topic.source_evidence_refs
            ):
                link.update(paragraph="", paragraph_sha256="", topic_binding_required=False)


def _record_routes(db, runs, claims, user_id, plan):
    assets = build_assets(plan.docs, include_yaml=False)
    bound = {(binding.knowledge_ref, binding.section_anchor): binding for binding in plan.bindings}
    topics = [binding.model_dump() for binding in bound.values()]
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
                        paragraph=c.paragraph,
                        paragraph_sha256=c.paragraph_sha256,
                        reason=c.reason,
                        status=status,
                        alternatives=c.other,
                    )
                )
                route = links[-1]
                route.pop("unbound_variant", None)
                route.pop("unbound_identity", None)
                if c.ref in plan.unbound_variant_refs:
                    route["unbound_variant"] = c.unbound_evidence
                    route["unbound_identity"] = _unbound_identity(
                        route, assets[c.ref], assets, topics, row.anchor
                    )
                _freeze_metric_route(links[-1], assets, plan.sql_variant_refs, bound, row.anchor)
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
    catalog = None
    texts, lines = {}, {}
    if warehouse and live.frozen.get("b_snapshot_ref"):
        try:
            catalog = PinnedZoneBCatalog.from_session(
                db, live.project_id, live.frozen["b_snapshot_ref"]
            )
        except ValueError:
            raise invalid() from None
        texts, lines = _document_texts(db, live.project_id, claims)
        claims = _separate_variants(claims, texts)
    plan = NativePlan(
        docs,
        list(claims.values()),
        warehouse,
        zone_b_catalog=catalog,
        document_texts=texts,
        document_lines=lines,
    )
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
    if plan.review_blockers:
        first = plan.review_blockers[0]
        for claim in claims.values():
            if claim.destination in (
                "metric",
                "rule",
                "topic",
                "pending_metrics",
                "unassigned",
                "scenario",
            ):
                claim.route(
                    "review_blocker", "", f"[{first['code']}] 同批存在阻断项：{first['message']}"
                )
                claim.paragraph = claim.paragraph_sha256 = ""
        plan.docs = deepcopy(plan.before)
        plan.bindings.clear()
        plan.unassigned.clear()
        plan.physical.clear()
        plan.sql_variant_refs.clear()
        plan.unbound_variant_refs.clear()
        plan.field_pairs.clear()
        changes = []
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
    if plan.physical:
        assets = analyze(
            db,
            project,
            plan.docs,
            live.frozen["b_snapshot_ref"],
            current_tree=False,
            include_yaml=False,
        )
        if any(ref not in assets or not assets[ref].sql_eligible for ref in plan.physical):
            raise invalid()
    if (
        not changes
        and not plan.review_blockers
        and not (live.proposal_id and live.source != "migration")
    ):
        return None
    if live.proposal_id:
        if plan.review_blockers:
            if live.previous_id or live.source != "migration":
                live.phase, live.blocker = "blocked", plan.review_blockers[0]["message"][:256]
            return None
        return _preview(db, live, changes, plan, settings, user_id)
    pending = []
    if plan.review_blockers:
        files, bases, manifest = [], {}, manifest_digest([])
        unique = {
            (b["target_ref"], b["code"], b["location"], b["message"]): b
            for b in plan.review_blockers
        }
        diagnostics = list(unique.values())
        impact = dict(
            review_only_blocker=True,
            blocker_codes=list(dict.fromkeys(b["code"] for b in diagnostics)),
            sql_variant_diagnostics=diagnostics,
            affected_metrics=list(dict.fromkeys(b["target_ref"] for b in diagnostics)),
        )
        pending = [
            PendingVerificationItemInput(
                item_id="pnd_" + digest(*key)[:12],
                target_ref=b["target_ref"],
                description=f"[{b['code']}] {b['message']}"[:512],
                required=True,
                status="UNRESOLVED",
            ).model_dump()
            for key, b in unique.items()
        ]
    else:
        result = validate_candidate(db, live, user_id=user_id, settings=settings, changes=changes)
        files = [asdict(f) for f in result.prepared_files]
        bases, manifest, impact = result.base_commits, result.manifest_sha256, result.impact_summary
        freeze_topics(db, live.project_id, files, impact, plan.bindings, 1)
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
            DistillationProposal.status.in_(
                ("pending_review",) if plan.review_blockers else ("pending_review", "approved")
            ),
            DistillationRevision.manifest_sha256 == manifest,
        )
    )
    for proposal, revision in prior:
        if json.loads(revision.evidence_items_json) != anchors:
            continue
        previous = verify_review_evidence(revision)
        if plan.review_blockers:
            if (
                not previous.get("review_only_blocker")
                or previous.get("sql_variant_diagnostics") != diagnostics
            ):
                continue
        elif previous.get("topic_evidence") != impact.get("topic_evidence"):
            continue
        for peer in runs:
            peer.proposal_id = proposal.proposal_id
            peer.revision = proposal.current_revision
        db.flush()
        if (
            proposal.current_revision == 1
            and proposal.status == "pending_review"
            and not plan.review_blockers
        ):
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
        base_commits=bases,
        manifest_sha256=manifest,
        impact_summary=impact,
        evidence_refs=[],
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
    return _build_proposal_detail(db, proposal_row) if proposal_row is not None else item
