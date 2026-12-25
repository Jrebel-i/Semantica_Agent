"""Separate immutable synthesis results from the revision under human review."""

import json
from uuid import uuid4

from sqlalchemy import JSON, ForeignKey, Index, String, UniqueConstraint, select
from sqlalchemy.orm import Mapped, mapped_column

from semantica_agent.db.base import Base
from semantica_agent.modules.documents.snapshots import require_current_evidence
from semantica_agent.modules.iam.usecases import _utc_now
from semantica_agent.modules.semantics.batch_validator import BatchFileChangeInput

from .evidence_ledger import Evidence, Run, coverage
from .evidence_sources import reauthorize
from .feedback import digest
from .models import DistillationProposal, DistillationRevision
from .regeneration import stale
from .synthesis_candidate import validate_candidate
from .usecases import (
    EvidenceAnchorInput,
    FileChangeInput,
    PatchDraftRequest,
    _zone_a_anchors,
    reviewed_files,
    verify_review_evidence,
)


class SynthesisPreview(Base):
    __tablename__ = "distillation_synthesis_previews"
    __table_args__ = (
        UniqueConstraint("run_id", "run_version"),
        Index("ix_synthesis_preview", "proposal_id", "revision", "sequence"),
    )
    sequence: Mapped[int] = mapped_column(primary_key=True)
    preview_id: Mapped[str] = mapped_column(String(32), unique=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("distillation_synthesis_runs.run_id"))
    run_version: Mapped[int]
    project_id: Mapped[str] = mapped_column(String(64))
    proposal_id: Mapped[str] = mapped_column(ForeignKey("distillation_proposals.proposal_id"))
    revision: Mapped[int]
    draft: Mapped[dict] = mapped_column(JSON)
    digest: Mapped[str] = mapped_column(String(64))
    adopted_revision: Mapped[int | None]


def latest_preview(db, proposal):
    return db.scalar(
        select(SynthesisPreview)
        .where(
            SynthesisPreview.project_id == proposal.project_id,
            SynthesisPreview.proposal_id == proposal.proposal_id,
            SynthesisPreview.revision == proposal.current_revision,
        )
        .order_by(SynthesisPreview.sequence.desc())
        .execution_options(populate_existing=True)
        .limit(1)
    )


def _signature(row, run, revision):
    reviewed_files(revision)
    verify_review_evidence(revision)
    return digest(
        row.preview_id,
        row.project_id,
        row.proposal_id,
        row.revision,
        row.run_id,
        row.run_version,
        run.frozen,
        run.previous_id,
        revision.manifest_sha256,
        revision.evidence_sha256,
        row.draft,
    )


_EXCLUDED_DESTINATIONS = frozenset({"skip", "unassigned", "reference", "reuse"})
_ROUTED_DESTINATIONS = frozenset(
    {"metric", "pending_metrics", "topic", "scenario", "skip", "reference", "unassigned", "reuse"}
)


def _pure_skip_alignment(run, merged_rows):
    return (
        run.source == "b_zone_alignment"
        and bool(merged_rows)
        and all(
            bool(row.rules) and all(link.get("destination") == "skip" for link in row.rules)
            for row in merged_rows
        )
    )


def included_link(link):
    return link.get("destination") not in _EXCLUDED_DESTINATIONS or (
        link.get("destination") == "reuse"
        and ("unbound_identity" in link or "physical_identity" in link)
    )


def excluded_evidence_spans(rows, included_spans):
    return {
        span_tuple(row.anchor)
        for row in rows
        if row.anchor.get("doc_id")
        and (
            row.status != "MERGED"
            or not row.required
            or span_tuple(row.anchor) not in included_spans
        )
    }


def merged_anchors(db, run, *, merged_rows=None):
    anchors = (
        list(merged_rows)
        if merged_rows is not None
        else list(
            db.scalars(
                select(Evidence)
                .where(Evidence.run_id == run.run_id, Evidence.status == "MERGED")
                .order_by(Evidence.fingerprint)
            )
        )
    )
    fresh = {}
    pure_skip_alignment = _pure_skip_alignment(run, anchors)
    for source in anchors:
        anchor = source.anchor
        if anchor["project_id"] != run.project_id:
            raise stale()
        span = {key: anchor[key] for key in ("doc_id", "version_id", "start_line", "end_line")}
        included = [link for link in source.rules if included_link(link)]
        if not included:
            if pure_skip_alignment:
                fresh[source.fingerprint] = EvidenceAnchorInput(
                    evidence_id=source.fingerprint, target_ref="", **span
                )
            continue
        targets = {link.get("target_ref") for link in included if link.get("target_ref")}
        for target in sorted(targets or {""}):
            key = digest(target, span) if target else source.fingerprint
            fresh[key] = EvidenceAnchorInput(evidence_id=key, target_ref=target, **span)
    return fresh


def span_tuple(item):
    if isinstance(item, dict):
        return (
            item.get("doc_id"),
            item.get("version_id"),
            item.get("start_line"),
            item.get("end_line"),
        )
    return (item.doc_id, item.version_id, item.start_line, item.end_line)


def publication_closed(db, runs, anchors=(), bindings=(), refs=()):
    from semantica_agent.semantic_audit.quarantine import provenance_closed

    ids = [r.run_id for r in runs]
    quarantined = list(
        db.scalars(
            select(Evidence).where(Evidence.run_id.in_(ids), Evidence.status == "QUARANTINED")
        )
    )
    if not quarantined:
        return True
    excluded = {row.fingerprint for row in quarantined}
    by_doc = {}
    for row in quarantined:
        doc, version, left, right = span_tuple(row.anchor)
        by_doc.setdefault(doc, []).append((version, left, right, row.fingerprint))
    merged = list(
        db.scalars(select(Evidence).where(Evidence.run_id.in_(ids), Evidence.status == "MERGED"))
    )
    published = {row.fingerprint for row in merged}
    public_spans = {span_tuple(row.anchor) for row in merged}
    for anchor in anchors:
        data = anchor if isinstance(anchor, dict) else anchor.model_dump()
        if data.get("source_type", "zone_a") == "zone_a":
            published.add(data.get("evidence_id"))
            public_spans.add(span_tuple(data))
    for binding in bindings:
        data = binding if isinstance(binding, dict) else binding.model_dump()
        public_spans.update(span_tuple(s) for s in data["source_evidence_refs"])
    for doc, version in _zone_a_anchors(list(refs), [], []):
        public_spans.add((doc, version, None, None))
    for doc, version, start, end in public_spans:
        for qversion, left, right, fingerprint in by_doc.get(doc, ()):
            if (not version or version == qversion) and (
                start is None or end is None or left <= end and start <= right
            ):
                published.add(fingerprint)
    return provenance_closed(published, excluded)


def is_span_excluded(span, excluded_spans):
    if not excluded_spans:
        return False
    coord = span_tuple(span) if not isinstance(span, tuple) else span
    if coord in excluded_spans:
        return True
    doc_id, version_id, start, end = coord
    if not isinstance(start, int) or not isinstance(end, int):
        return False
    return any(
        ed == doc_id
        and ev == version_id
        and isinstance(es, int)
        and isinstance(ee, int)
        and es <= start
        and end <= ee
        for ed, ev, es, ee in excluded_spans
    )


def is_inactive_doc(doc_id, version_id, active, versions, run_versions):
    if not doc_id:
        return False
    return (doc_id in versions and version_id != versions[doc_id]) or (
        bool(active) and doc_id not in active and doc_id not in run_versions
    )


def _coord_identity(item):
    if item.source_type == "zone_a" and item.doc_id is not None:
        return (item.source_type, span_tuple(item), item.target_ref)
    return None


def _run_owned_target_refs(run, all_rows, revision):
    from semantica_agent.modules.semantics.mapping_types import build_assets

    from .native_plan import _aliases

    owned = {""}
    for row in all_rows:
        for link in row.rules or ():
            if isinstance(link, dict) and link.get("target_ref"):
                owned.add(str(link["target_ref"]))
    target_key = (run.target or "").casefold()
    if target_key:
        try:
            files, _ = reviewed_files(revision)
            docs = {
                f["file_path"]: f["structured_doc"]
                for f in files
                if f.get("operation") != "delete" and f.get("structured_doc") is not None
            }
            for asset in build_assets(docs, include_yaml=False).values():
                if target_key in _aliases(asset):
                    owned.add(asset.ref)
        except Exception:
            pass
    return owned


def _evidence(db, run, revision, extra_anchors=None):
    from semantica_agent.modules.documents.snapshots import _active

    all_rows = list(
        db.scalars(
            select(Evidence).where(Evidence.run_id == run.run_id).order_by(Evidence.fingerprint)
        )
    )
    merged_rows = [row for row in all_rows if row.status == "MERGED"]
    routed = any(
        "asset_identity" in link
        or bool(link.get("target_ref"))
        or link.get("destination") in _ROUTED_DESTINATIONS
        for row in merged_rows
        for link in row.rules
    )
    run_fresh = merged_anchors(db, run, merged_rows=merged_rows)
    run_fresh_spans = {span_tuple(item) for item in run_fresh.values() if item.doc_id}
    excluded_spans = excluded_evidence_spans(all_rows, run_fresh_spans)
    owned_refs = _run_owned_target_refs(run, all_rows, revision)
    fresh = dict(run_fresh)
    fresh_keys = {
        identity for item in fresh.values() if (identity := _coord_identity(item)) is not None
    }
    active = {doc_id: version_id for doc_id, version_id, _ in _active(db, run.project_id)}
    run_versions = {
        source.anchor["doc_id"]: source.anchor["version_id"]
        for source in all_rows
        if source.anchor.get("doc_id") and source.anchor.get("version_id")
    }
    versions = {**active, **run_versions}
    for item in fresh.values():
        if item.doc_id and item.version_id:
            versions.setdefault(item.doc_id, item.version_id)
    for extra in extra_anchors or ():
        item = EvidenceAnchorInput.model_validate(extra)
        if item.source_type == "zone_a" and (
            is_inactive_doc(item.doc_id, item.version_id, active, versions, run_versions)
            or (
                (item.target_ref or "") in owned_refs
                and is_span_excluded(span_tuple(item), excluded_spans)
            )
        ):
            continue
        identity = _coord_identity(item)
        if item.evidence_id in fresh or (identity is not None and identity in fresh_keys):
            continue
        fresh[item.evidence_id] = item
        if identity is not None:
            fresh_keys.add(identity)
    refs = []
    for ref in json.loads(revision.evidence_refs_json):
        doc, sep, version = ref.strip().partition("#")[0].partition("@")
        if doc.startswith(("doc_", "doc:")):
            if (
                routed
                or doc in run_versions
                or (sep and is_inactive_doc(doc, version, active, versions, run_versions))
            ):
                continue
        refs.append(ref)
    items = []
    for prior in json.loads(revision.evidence_items_json):
        item = EvidenceAnchorInput.model_validate(prior)
        if item.source_type == "zone_a" and is_inactive_doc(
            item.doc_id, item.version_id, active, versions, run_versions
        ):
            continue
        if routed and item.source_type == "zone_a" and not item.target_ref:
            continue
        if (
            item.source_type == "zone_a"
            and (item.target_ref or "") in owned_refs
            and (
                is_span_excluded(span_tuple(item), excluded_spans)
                or (
                    item.doc_id in run_versions
                    and item.start_line is None
                    and item.end_line is None
                )
            )
        ):
            continue
        identity = _coord_identity(item)
        if item.evidence_id in fresh:
            if item != fresh[item.evidence_id]:
                raise stale()
            continue
        if identity is not None and identity in fresh_keys:
            continue
        items.append(item)
        if identity is not None:
            fresh_keys.add(identity)
    return refs, [*items, *fresh.values()]


def refresh_evidence(db, run, *, settings, user_id=None):
    """Preserve the hand-edited files and submit only refreshed evidence for review."""
    revision = db.scalar(
        select(DistillationRevision).where(
            DistillationRevision.project_id == run.project_id,
            DistillationRevision.proposal_id == run.proposal_id,
            DistillationRevision.revision == run.revision,
        )
    )
    if not revision:
        raise stale()
    files, _ = reviewed_files(revision)
    changes = [
        BatchFileChangeInput(f["file_path"], f["operation"], yaml_content=f["yaml_content"])
        for f in files
    ]
    return prepare_preview(db, run, settings=settings, changes=changes, user_id=user_id)


def prepare_preview(
    db, run, *, settings, changes, user_id=None, topic_bindings=None, extra_anchors=None
):
    """Store an idempotent preview in the worker's fenced result transaction."""
    uid = run.user_id if user_id is None else user_id
    result = validate_candidate(db, run, settings=settings, user_id=uid, changes=changes)
    live = db.get(Run, run.run_id)
    if not live.proposal_id or live.proposal_id != run.proposal_id or live.revision != run.revision:
        raise stale()
    revision = db.scalar(
        select(DistillationRevision)
        .join(
            DistillationProposal,
            DistillationProposal.proposal_id == DistillationRevision.proposal_id,
        )
        .where(
            DistillationProposal.project_id == live.project_id,
            DistillationProposal.proposal_id == live.proposal_id,
            DistillationProposal.current_revision == live.revision,
            DistillationProposal.status == "pending_review",
            DistillationRevision.project_id == live.project_id,
            DistillationRevision.revision == live.revision,
        )
    )
    if not revision:
        raise stale()
    _, bases = reviewed_files(revision)
    if any(path in bases and base != bases[path] for path, base in result.base_commits.items()):
        raise stale()
    refs, items = _evidence(db, live, revision, extra_anchors=extra_anchors)
    proposal = db.get(DistillationProposal, live.proposal_id)
    planning_runs = [
        live,
        *(r for r in current_runs(db, proposal, lock=False) if r.run_id != live.run_id),
    ]
    bindings = [
        *json.loads(revision.impact_summary_json).get("topic_evidence", []),
        *(topic_bindings or ()),
    ]
    if not publication_closed(db, planning_runs, items, bindings, refs):
        raise stale()
    if not _zone_a_anchors(
        refs, [item.model_dump() for item in items], json.loads(revision.conflicts_json)
    ):
        return None
    draft = PatchDraftRequest(
        expected_revision=live.revision,
        preview_manifest_sha256=result.manifest_sha256,
        files=[
            FileChangeInput(
                file_path=f.file_path, operation=f.operation, yaml_content=f.yaml_content
            )
            for f in result.prepared_files
        ],
        evidence_refs=refs,
        evidence_items=items,
        **({"topic_bindings": topic_bindings} if topic_bindings else {}),
        summary_note="采纳知识归并预览",
    ).model_dump(mode="json", exclude_unset=True)
    if any(r.config.get("partial_quarantine_enabled") is True for r in planning_runs):
        from .synthesis_draft import quarantined_items
        from .synthesis_router import _public_target, _run_restricted

        restricted = _run_restricted(db, [r.run_id for r in planning_runs])
        labels = {r.target: _public_target(db, r, restricted=restricted) for r in planning_runs}
        items_by_id = {item["item_id"]: item for item in json.loads(revision.pending_items_json)}
        for item in quarantined_items(
            db, planning_runs, restricted=restricted, public_labels=labels
        ):
            items_by_id.setdefault(item["item_id"], item)
        draft["pending_items"] = list(items_by_id.values())
    previous = db.scalar(
        select(SynthesisPreview).where(
            SynthesisPreview.run_id == live.run_id, SynthesisPreview.run_version == live.version
        )
    )
    if previous:
        if previous.draft != draft or previous.digest != _signature(previous, live, revision):
            raise stale()
        return previous
    row = SynthesisPreview(
        preview_id="synth_" + uuid4().hex[:26],
        run_id=live.run_id,
        run_version=live.version,
        project_id=live.project_id,
        proposal_id=live.proposal_id,
        revision=live.revision,
        draft=draft,
    )
    row.digest = _signature(row, live, revision)
    db.add(row)
    db.flush()
    return row


def checked_preview(db, proposal, revision, preview_id, *, user_id, settings, adopt=False):
    row = latest_preview(db, proposal)
    if not row or row.preview_id != preview_id or row.adopted_revision is not None:
        raise stale()
    run = db.get(Run, row.run_id, with_for_update=adopt, populate_existing=True)
    if (
        not run
        or proposal.status != "pending_review"
        or run.phase != "merged"
        or run.version != row.run_version
        or run.revision != row.revision
        or run.proposal_id != row.proposal_id
        or run.project_id != row.project_id
        or run.frozen.get("project_id") != row.project_id
        or run.blocker
        or row.digest != _signature(row, run, revision)
    ):
        raise stale()
    reauthorize(db, user_id=user_id, frozen=run.frozen, settings=settings)
    if run.source != "migration":
        from .regeneration_sources import verify_link

        # A new analysis can replace A anchors. It must not silently rebase human B/C edits.
        if any(
            getattr(revision, key) != run.frozen[key] for key in ("base_c_commit", "b_snapshot_ref")
        ):
            raise stale()
        verify_link(db, proposal, run.frozen, user_id, provenance_only=bool(run.previous_id))
    if coverage(db, run.run_id)["blocked"]:
        raise stale()
    draft = PatchDraftRequest.model_validate(row.draft)
    anchors = _zone_a_anchors(
        draft.evidence_refs or [],
        [item.model_dump() for item in draft.evidence_items or []],
        json.loads(revision.conflicts_json),
    )
    versions = require_current_evidence(
        db, run.project_id, run.frozen["a_snapshot_ref"], {doc for doc, _ in anchors}
    )
    if not anchors or not anchors.issubset(versions.items()):
        raise stale()
    if adopt:
        db.refresh(proposal)
        if (
            proposal.status != "pending_review"
            or proposal.current_revision != row.revision
            or latest_preview(db, proposal) is not row
        ):
            raise stale()
        if proposal.source == "migration" and run.previous_id:
            # The adopted target replaces its parent. Other targets remain part of this revision.
            for peer in current_runs(db, proposal):
                if peer.run_id == run.previous_id:
                    continue
                if peer.revision != row.revision or peer.frozen != run.frozen:
                    raise stale()
                peer.revision = row.revision + 1
                peer.version += 1
                peer.updated_at = _utc_now()
        row.adopted_revision = run.revision = row.revision + 1
        run.version += 1
        run.updated_at = _utc_now()
    return draft


def _linked_runs(db, proposal, *, lock=True):
    stmt = (
        select(Run)
        .where(Run.project_id == proposal.project_id, Run.proposal_id == proposal.proposal_id)
        .order_by(Run.run_id)
    )
    if lock:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    return {run.run_id: run for run in db.scalars(stmt)}


def current_runs(db, proposal, *, lock=True):
    """Keep each original binding until an explicit adoption supersedes its lineage."""
    return _active_runs(db, proposal, _linked_runs(db, proposal, lock=lock))


def _active_runs(db, proposal, runs):
    if not runs:
        return []
    active = {rid for rid, run in runs.items() if run.previous_id not in runs}
    adopted = db.scalars(
        select(SynthesisPreview.run_id)
        .where(
            SynthesisPreview.project_id == proposal.project_id,
            SynthesisPreview.proposal_id == proposal.proposal_id,
            SynthesisPreview.adopted_revision.is_not(None),
        )
        .order_by(SynthesisPreview.adopted_revision)
    )
    for rid in adopted:
        if rid not in runs:
            raise stale()
        parent = runs[rid].previous_id
        seen = {rid}
        while parent in runs and parent not in active:
            if parent in seen:
                raise stale()
            seen.add(parent)
            parent = runs[parent].previous_id
        active.discard(parent)
        active.add(rid)
    if not active:
        raise stale()
    return [runs[rid] for rid in active]


def advance_review(db, proposal, prior_revision):
    """Manual edits and explicit reopening retain the adopted evidence binding."""
    from .synthesis_worker import cancel

    runs = _linked_runs(db, proposal)
    active = _active_runs(db, proposal, runs)
    pending = latest_preview(db, proposal) if runs and proposal.source != "manual" else None
    refresh = runs.get(pending.run_id) if pending and pending.adopted_revision is None else None
    if refresh and (
        refresh.phase != "merged"
        or (refresh.version != pending.run_version and refresh not in active)
    ):
        refresh = None
    for run in runs.values():
        if run.revision != prior_revision:
            continue
        if run.phase == "queued":
            cancel(db, run)
            run.phase = "cancelled"
        elif run not in active and run is not refresh:
            continue
        if run in active or run is refresh:
            run.revision = prior_revision + 1
        run.version += 1
        run.updated_at = _utc_now()
    if refresh:
        db.info["synthesis_locked"] = (db.get_transaction(), refresh.run_id)
    return refresh


def rebase_preview(db, run, settings, user_id):
    """Replan from verified statements only. A reconciliation failure must not lose an edit."""
    from semantica_agent.core.errors import AppError

    from .synthesis_draft import materialize
    from .synthesis_records import verify_run_origin

    try:
        with db.begin_nested():
            verify_run_origin(db, run, user_id)
            preview = materialize(db, run, settings=settings, user_id=user_id)
            if not preview and not run.blocker:
                raise stale()
    except AppError:
        run.phase = "blocked"
        run.blocker = "人工稿或来源已变化，请核对依赖和原文后重新分析"
