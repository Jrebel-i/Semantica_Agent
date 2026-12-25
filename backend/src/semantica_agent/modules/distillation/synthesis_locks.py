"""Read immutable evidence first, then serialize project, proposal, run and job in order."""

import json
import re
from collections import defaultdict
from collections.abc import Mapping
from types import SimpleNamespace

import sqlglot
from sqlalchemy import select
from sqlglot import exp

from semantica_agent.core.errors import AppError
from semantica_agent.modules.documents.models import ZoneADocumentVersion
from semantica_agent.modules.documents.snapshots import _active, preload_evidence
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.semantics.mapping_types import build_assets
from semantica_agent.modules.semantics.models import ZoneCFile
from semantica_agent.modules.semantics.validator import load_zone_c
from semantica_agent.semantic_audit.contracts import PhysicalEvidenceItem

from . import approved_evidence
from .evidence_identity import Rule, parse_statement
from .evidence_ledger import Evidence, Run, invalid
from .models import DistillationProposal, DistillationRevision
from .native_plan import _aliases, asset_applicable_scope
from .sql_variant_admission import _canonical_filter, variant_filter_suffix, variant_scope_suffix
from .sql_variant_plan import _document_rows, _sections, has_physical_context


def cited_documents(revision):
    from .usecases import _zone_a_anchors

    impact = json.loads(revision.impact_summary_json)
    anchors = _zone_a_anchors(
        json.loads(revision.evidence_refs_json),
        json.loads(revision.evidence_items_json),
        json.loads(revision.conflicts_json),
    )
    return {doc for doc, _ in anchors} | {
        s["doc_id"] for t in impact.get("topic_evidence", []) for s in t["source_evidence_refs"]
    }


def prepare(db, pid, proposal_ids, *, preview=False, documents=()):
    """Pin referenced payloads. Recheck versions and events under the project lock."""
    from .synthesis_preview import latest_preview
    from .usecases import _zone_a_anchors

    docs = set(documents)
    if proposal_ids:
        pairs = db.execute(
            select(DistillationProposal, DistillationRevision)
            .join(
                DistillationRevision,
                (DistillationRevision.proposal_id == DistillationProposal.proposal_id)
                & (DistillationRevision.revision == DistillationProposal.current_revision),
            )
            .where(
                DistillationProposal.project_id == pid,
                DistillationRevision.project_id == pid,
                DistillationProposal.proposal_id.in_(proposal_ids),
            )
        )
        for proposal, revision in pairs:
            docs.update(cited_documents(revision))
            if preview and (row := latest_preview(db, proposal)):
                anchors = _zone_a_anchors(
                    row.draft.get("evidence_refs", []),
                    row.draft.get("evidence_items", []),
                    json.loads(revision.conflicts_json),
                )
                docs.update(doc for doc, _ in anchors)
    preload_evidence(db, pid, docs)


def lock_scope(db, pid, proposal_ids, *, read=False):
    db.get(Project, pid, with_for_update={"read": read}, populate_existing=True)
    if proposal_ids:
        list(
            db.scalars(
                select(DistillationProposal)
                .where(
                    DistillationProposal.project_id == pid,
                    DistillationProposal.proposal_id.in_(proposal_ids),
                )
                .order_by(DistillationProposal.proposal_id)
                .with_for_update(read=read)
                .execution_options(populate_existing=True)
            )
        )


def _norm_variant_filter(predicate: str) -> str:
    try:
        tree = sqlglot.parse_one(predicate, read="doris")
        for col in tree.find_all(exp.Column):
            col.set("table", None)
            col.set("db", None)
            col.set("catalog", None)
        for node in tree.walk():
            if isinstance(node, exp.Identifier) and not node.quoted:
                node.set("this", node.this.lower())
        return _canonical_filter(tree.sql(dialect="doris"))
    except (sqlglot.errors.SqlglotError, RecursionError):
        return _canonical_filter(predicate)


_VARIANT_V_SUFFIX = re.compile(r"_v[0-9a-f]{16}$")
_VARIANT_S_SUFFIX = re.compile(r"_s[0-9a-f]{20}$")


def _extract_asset_scope(asset, rules):
    for rule in rules:
        scope = asset_applicable_scope(asset, rule)
        if scope is not None:
            return scope
    return asset_applicable_scope(asset)


def _matches_unscoped_asset(asset, candidates, filter_sets, explicit_scopes, all_rules):
    if not explicit_scopes:
        return True
    asset_scope = _extract_asset_scope(asset, all_rules)
    if asset_scope is not None:
        return asset_scope in explicit_scopes
    return not any(
        peer.ref.endswith(variant_scope_suffix(f, sc))
        for peer in candidates
        for f in filter_sets
        for sc in explicit_scopes
    )


def _narrow_same_name_variants(db, pid, candidates, target_rows, extra_rules=()):
    if len(candidates) <= 1:
        return {asset.ref for asset in candidates}
    doc_filter_cache: dict[tuple[str, str], tuple[str, ...] | None] = {}
    filter_scope_pairs: set[tuple[tuple[str, ...], str | None]] = set()
    all_rules: list[Rule] = []
    by_fp = extra_rules if isinstance(extra_rules, Mapping) else None
    global_extra = [] if by_fp is not None else [r for r in extra_rules if isinstance(r, Rule)]
    all_rules.extend(global_extra)
    for row in target_rows:
        if not row.required or not isinstance(row.anchor, dict):
            continue
        doc_id, ver_id = row.anchor.get("doc_id"), row.anchor.get("version_id")
        row_filters: tuple[str, ...] | None = None
        structured = [link for link in row.rules or () if "physical_evidence" in link]
        if structured:
            for link in structured:
                for raw in link["physical_evidence"]:
                    item = PhysicalEvidenceItem.model_validate(raw)
                    filters = tuple(sorted(_norm_variant_filter(f) for f in item.required_filters))
                    filter_scope_pairs.add((filters, link["rule"].get("applicable_scope")))
        elif doc_id and ver_id:
            pair = (doc_id, ver_id)
            if pair not in doc_filter_cache:
                ver = db.get(ZoneADocumentVersion, ver_id)
                text = (
                    ver.normalized_text
                    if ver is not None and ver.project_id == pid and ver.doc_id == doc_id
                    else ""
                )
                if text and has_physical_context(text):
                    sections = _sections(text)
                    doc_filter_cache[pair] = tuple(
                        sorted(
                            {
                                _norm_variant_filter(r.predicate)
                                for r in _document_rows(sections)
                                if r.predicate and r.filter_kind == "required"
                            }
                        )
                    )
                else:
                    doc_filter_cache[pair] = None
            row_filters = doc_filter_cache[pair]
        row_rules: list[Rule] = []
        if by_fp is not None:
            row_rules.extend(r for r in by_fp.get(row.fingerprint, ()) if isinstance(r, Rule))
        for link in row.rules or ():
            if isinstance(link, dict) and link.get("rule"):
                try:
                    stmt = parse_statement(link["rule"])
                except ValueError:
                    continue
                if isinstance(stmt, Rule):
                    row_rules.append(stmt)
        all_rules.extend(row_rules)
        effective_rules = row_rules or global_extra
        row_scopes = {
            r.applicable_scope.strip() for r in effective_rules if r.applicable_scope.strip()
        }
        if row_filters is not None:
            if row_scopes:
                for sc in row_scopes:
                    filter_scope_pairs.add((row_filters, sc))
            else:
                filter_scope_pairs.add((row_filters, None))
    if not filter_scope_pairs:
        return {asset.ref for asset in candidates}
    kept = set()
    for asset in candidates:
        ref = asset.ref
        if asset.kind == "metric":
            ext = (asset.payload.get("nonportable_extensions") or [{}])[0].get("data", {})
            asset_filters = tuple(
                sorted(_norm_variant_filter(f) for f in ext.get("required_filters", ()))
            )
            matched_scopes = {sc for f, sc in filter_scope_pairs if f == asset_filters}
            if not matched_scopes:
                continue
            explicit_scopes = {sc for sc in matched_scopes if sc is not None}
            if _VARIANT_S_SUFFIX.search(ref):
                if None in matched_scopes or any(
                    ref.endswith(variant_scope_suffix(asset_filters, s)) for s in explicit_scopes
                ):
                    kept.add(ref)
            elif None in matched_scopes or _matches_unscoped_asset(
                asset, candidates, (asset_filters,), explicit_scopes, all_rules
            ):
                kept.add(ref)
        elif asset.kind == "pending_metric":
            if _VARIANT_S_SUFFIX.search(ref):
                fallback_scope = _extract_asset_scope(asset, all_rules)
                for f, sc in filter_scope_pairs:
                    cand_scopes = {sc} if sc else ({fallback_scope} if fallback_scope else set())
                    if any(ref.endswith(variant_scope_suffix(f, s)) for s in cand_scopes):
                        kept.add(ref)
                        break
            else:
                if _VARIANT_V_SUFFIX.search(ref):
                    matched_pairs = [
                        (f, sc)
                        for f, sc in filter_scope_pairs
                        if (suf := variant_filter_suffix(f)) and ref.endswith(suf)
                    ]
                else:
                    matched_pairs = [(f, sc) for f, sc in filter_scope_pairs if f == ()]
                if not matched_pairs:
                    continue
                matched_filters = {f for f, _ in matched_pairs}
                explicit_scopes = {sc for _, sc in matched_pairs if sc is not None}
                if any(sc is None for _, sc in matched_pairs) or _matches_unscoped_asset(
                    asset, candidates, matched_filters, explicit_scopes, all_rules
                ):
                    kept.add(ref)
        else:
            kept.add(ref)
    return kept or {asset.ref for asset in candidates}


def _reused_cited_documents(
    db, pid, targets, target_refs, rows_by_target=None, scopes_by_target=None
):
    if not targets and not target_refs:
        return set()
    rows = list(db.scalars(select(ZoneCFile).where(ZoneCFile.project_id == pid)))
    if not rows:
        return set()
    by_path = {row.file_path: row for row in rows}
    docs_map = {row.file_path: load_zone_c(row.file_path, row.yaml_content) for row in rows}
    assets = build_assets(docs_map, include_yaml=False)
    routed_targets = set()
    matched_refs = set()
    for asset in assets.values():
        if asset.kind in ("metric", "pending_metric") and asset.ref in target_refs:
            matched_refs.add(asset.ref)
            routed_targets.update(_aliases(asset))
    unrouted_targets = targets - routed_targets
    by_target = {}
    for asset in assets.values():
        if asset.kind not in ("metric", "pending_metric"):
            continue
        overlap = _aliases(asset) & unrouted_targets
        for name in overlap:
            by_target.setdefault(name, []).append(asset)
    rows_map = rows_by_target or {}
    scopes_map = scopes_by_target or {}
    for name, candidates in by_target.items():
        matched_refs.update(
            _narrow_same_name_variants(
                db, pid, candidates, rows_map.get(name, ()), scopes_map.get(name, ())
            )
        )
    if not matched_refs:
        return set()
    topic_refs = {
        link["ref"]
        for ref in matched_refs
        for link in assets[ref].payload.get("knowledge_refs", [])
        if isinstance(link, dict) and link.get("ref") in assets
    }
    paths = {assets[ref].file_path for ref in matched_refs | topic_refs}
    try:
        overlays = approved_evidence.successors(db, pid, approved_evidence.approvals(db, pid))
    except AppError:
        return set()
    active_docs = {doc_id for doc_id, _, _ in _active(db, pid)}
    docs = set()
    for path in sorted(paths):
        try:
            records = approved_evidence.ledger(db, pid, path, by_path[path].commit_sha, overlays)
        except AppError:
            continue
        for (ref, anchor), (_, sources, _) in records.items():
            if not (
                (anchor is None and ref in matched_refs)
                or (anchor is not None and ref in topic_refs)
            ):
                continue
            for source in sources:
                if isinstance(source, dict) and source.get("doc_id"):
                    doc_id = source["doc_id"]
                    if not active_docs or doc_id in active_docs:
                        docs.add(doc_id)
                elif isinstance(source, str):
                    doc = source.strip().partition("#")[0].partition("@")[0]
                    if doc.startswith(("doc_", "doc:")) and (not active_docs or doc in active_docs):
                        docs.add(doc)
    return docs


def lock_run(
    db,
    rid,
    *,
    pid=None,
    read=False,
    completing=False,
    preflight=True,
    preload_only=False,
    completing_rules=None,
    completing_metadata=None,
):
    stmt = select(Run).filter_by(run_id=rid)
    if pid is not None:
        stmt = stmt.filter_by(project_id=pid)
    prior = db.scalar(stmt)
    if not prior:
        return None
    pid, proposal_id = prior.project_id, prior.proposal_id
    ids = {proposal_id} if proposal_id else set()
    docs = set()
    targets = set()
    target_refs = set()
    rows_by_target = defaultdict(list)
    rules_by_target: dict[str, dict[str, list[Rule]]] = defaultdict(lambda: defaultdict(list))
    if completing and preflight:
        task_runs = list(
            db.scalars(select(Run).where(Run.project_id == pid, Run.task_id == prior.task_id))
        )
        run_target_map = {r.run_id: r.target.casefold() for r in task_runs if r.target}
        targets = set(run_target_map.values())
        for fp, values in (completing_rules or {}).items():
            for rule in values:
                if isinstance(rule, Rule):
                    t_key = (
                        rule.target.casefold() if rule.target else (prior.target or "").casefold()
                    )
                    if t_key:
                        rules_by_target[t_key][fp].append(rule)
        ev_rows = list(
            db.scalars(
                select(Evidence)
                .join(Run, Run.run_id == Evidence.run_id)
                .where(Run.project_id == pid, Run.task_id == prior.task_id)
            )
        )
        for row in ev_rows:
            t_key = run_target_map.get(row.run_id, "")
            if t_key:
                if (
                    row.run_id == rid
                    and completing_metadata
                    and row.fingerprint in completing_metadata
                ):
                    from .evidence_identity import semantic_fingerprint

                    links = [
                        dict(
                            completing_metadata[row.fingerprint][semantic_fingerprint(r)],
                            rule=r.model_dump(),
                        )
                        for r in completing_rules.get(row.fingerprint, ())
                    ]
                    rows_by_target[t_key].append(
                        SimpleNamespace(
                            anchor=row.anchor,
                            required=row.required,
                            fingerprint=row.fingerprint,
                            rules=links,
                        )
                    )
                else:
                    rows_by_target[t_key].append(row)
            if (
                not proposal_id
                and row.required
                and isinstance(row.anchor, dict)
                and row.anchor.get("doc_id")
            ):
                docs.add(row.anchor["doc_id"])
            for link in row.rules or ():
                if isinstance(link, dict):
                    if link.get("target"):
                        lt = str(link["target"]).casefold()
                        targets.add(lt)
                        if lt != t_key:
                            rows_by_target[lt].append(row)
                    if link.get("target_ref"):
                        target_refs.add(str(link["target_ref"]))
    if preflight:
        prepare(db, pid, ids, documents=docs)
        if completing:
            reused_docs = _reused_cited_documents(
                db, pid, targets, target_refs, rows_by_target, rules_by_target
            )
            if reused_docs - docs:
                prepare(db, pid, ids, documents=docs | reused_docs)
    if preload_only:
        return prior
    lock_scope(db, pid, ids, read=read)
    live = db.scalar(stmt.with_for_update(read=read).execution_options(populate_existing=True))
    if not live or live.project_id != pid or live.proposal_id != proposal_id:
        raise invalid()
    db.info["synthesis_locked"] = (db.get_transaction(), rid)
    return live
