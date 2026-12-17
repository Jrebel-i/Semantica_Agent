"""Compile immutable S04/S05/S06 inputs. Never consult draft or working-tree text."""

import hashlib
import json
from collections import defaultdict

from sqlalchemy import select
from sqlalchemy.orm import Session

from semantica_agent.config import Settings
from semantica_agent.core.errors import AppError
from semantica_agent.modules.distillation.models import DistillationDecision, DistillationRevision
from semantica_agent.modules.distillation.usecases import (
    _zone_a_anchors,
    reviewed_files,
    verify_review_evidence,
)
from semantica_agent.modules.documents import snapshots
from semantica_agent.modules.documents.models import ZoneADocument, ZoneASnapshotEvent
from semantica_agent.modules.documents.parser import PARSER_VERSION
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.semantics.batch_validator import _own_payload
from semantica_agent.modules.semantics.ledger import _current_files, analyze
from semantica_agent.modules.semantics.mapping_types import build_assets
from semantica_agent.modules.semantics.models import ZoneCCommit, ZoneCCommitRun
from semantica_agent.modules.semantics.native import REVISION, validate_tree
from semantica_agent.modules.semantics.scoped import metric_index
from semantica_agent.modules.semantics.usecases import _resolve_git_adapter
from semantica_agent.modules.semantics.validator import (
    LAYER_VERSION_MAP,
    StrictYamlError,
    load_strict_yaml,
    load_zone_c,
    validate_zone_c_path,
)
from semantica_agent.modules.warehouse.models import DtbPullConfig, ZoneBTableSnapshot
from semantica_agent.modules.warehouse.parser import b1_column
from semantica_agent.modules.warehouse.publication import VERSION, check_delivery, latest_success
from semantica_agent.modules.warehouse.usecases import _scope

_CHUNK_SIZE = 1500


def _chunks(view, source, zone, text, **metadata):
    prefix = f"{source}:{metadata['start_line']}" if zone == "A" else source
    if zone == "C" and "section_anchor" in metadata:
        prefix = f"{source}:{metadata['section_anchor']}"
    for offset in range(0, len(text), _CHUNK_SIZE):
        body = text[offset : offset + _CHUNK_SIZE]
        if body.strip():
            view["chunks"].append(
                dict(id=f"{prefix}:{offset}", zone=zone, source=source, text=body, **metadata)
            )


def _line_groups(lines):
    """Split between lines when possible. A single long row retains its anchor."""
    length = start = 0
    for i, line in enumerate(lines):
        if i > start and length + len(line["text"]) > _CHUNK_SIZE:
            yield lines[start:i]
            start = i
            length = 0
        length += len(line["text"]) + 1
    if lines:
        yield lines[start:]


def _documents(session, project_id, view, nodes):
    # Require a matching publication event even if a broken FK or missing digest
    # would otherwise remove a document from S04's active inner join.
    active = snapshots._active(session, project_id)
    last = {}
    for event in session.scalars(
        select(ZoneASnapshotEvent)
        .where(ZoneASnapshotEvent.project_id == project_id)
        .order_by(ZoneASnapshotEvent.event_id)
    ):
        last[event.doc_id] = event
    expected = {
        k: (v.version_id, v.snapshot_sha256) for k, v in last.items() if v.kind != "withdrawn"
    }
    published = {
        row.doc_id: row
        for row in session.execute(
            select(
                ZoneADocument.doc_id,
                ZoneADocument.published_version_id,
                ZoneADocument.folder_path,
                ZoneADocument.filename,
            ).where(
                ZoneADocument.project_id == project_id,
                ZoneADocument.is_deprecated.is_(False),
                ZoneADocument.published_version_id.is_not(None),
            )
        )
    }
    selected = {doc: row.published_version_id for doc, row in published.items()}
    if expected != {d: (v, h) for d, v, h in active} or selected != {d: v for d, v, _ in active}:
        raise ValueError("Incomplete document snapshot")
    cutoff = max((v.event_id for v in last.values()), default=0)
    view["a_version"] = snapshots._snapshot_ref(project_id, cutoff, active)
    for doc, version, digest in active:
        data = snapshots.verified_payload(session, project_id, doc, version, digest)
        meta = {
            key: data[key]
            for key in (
                "version_id",
                "parser_version",
                "content_sha256",
                "generate_model",
                "verify_model",
            )
        }
        row = published[doc]
        path = "/".join(filter(None, ["quick_base", row.folder_path, row.filename]))
        view["documents"][doc] = dict(
            meta,
            file_path=path,
            snapshot_sha256=digest,
            event_id=last[doc].event_id,
            line_count=len(data["lines"]),
        )
        nodes[doc] = dict(id=doc, zone="A", kind="document", sources=[], **meta)
        previous = 0
        for sec in data["sections"]:
            key = version + ":" + sec["section_id"]
            nodes[key] = dict(id=key, zone="A", kind="section", sources=[doc], **sec)
            # S04 attaches the preamble before the first heading to sec_1 too.
            end = sec["end_line"]
            if not previous < sec["start_line"] <= end <= len(data["lines"]):
                raise ValueError("Invalid section")
            for lines in _line_groups(data["lines"][previous:end]):
                _chunks(
                    view,
                    key,
                    "A",
                    "\n".join(line["text"] for line in lines),
                    doc_id=doc,
                    version_id=version,
                    section_id=sec["section_id"],
                    start_line=lines[0]["line_no"],
                    end_line=lines[-1]["line_no"],
                )
            previous = end
        if previous != len(data["lines"]):
            raise ValueError("Incomplete sections")
        for mention in data["mentions"]:
            if (mention["project_id"], mention["doc_id"], mention["version_id"]) != (
                project_id,
                doc,
                version,
            ):
                raise ValueError("Invalid mention")
            # A model's proposed match is not an approved evidence link.
            mention.pop("matched_entity_ref", None)
            view["mentions"].append(mention)
            key = mention["mention_id"]
            nodes[key] = dict(
                id=key,
                zone="A",
                kind="mention",
                sources=[version + ":" + mention["section_id"]],
                **mention,
            )


def _warehouse(session, settings, project_id, view, nodes):
    batch = latest_success(session, project_id)
    config = session.get(DtbPullConfig, project_id)
    if not batch or batch.snapshot_status != "imported" or not config:
        raise ValueError("Missing verified warehouse snapshot")
    scope, valid = _scope(config, settings)
    if not valid or scope != json.loads(batch.scope_snapshot_json)["catalog_whitelist"]:
        raise ValueError("Invalid warehouse scope")
    digest = check_delivery(
        session, settings.resolved_zone_a_snapshot_root / "zone_b", config, batch
    )
    view.update(
        b_version=batch.batch_id, scope_hash=batch.scope_hash, scope=scope, manifest_sha256=digest
    )
    view["policy"]["max_deletions"] = config.max_deletions
    tables = session.scalars(
        select(ZoneBTableSnapshot)
        .where(
            ZoneBTableSnapshot.project_id == project_id,
            ZoneBTableSnapshot.batch_id == batch.batch_id,
        )
        .order_by(ZoneBTableSnapshot.table_fqn)
    )
    for table in tables:
        b1 = load_strict_yaml(table.b1_ossie_yaml)
        # The ledger checks derived columns. They must describe the delivered B1 exactly.
        columns = [b1_column(c) for c in json.loads(table.columns_json)]
        if (
            b1["table_fqn"] != table.table_fqn
            or b1["query_policy"] != table.query_policy
            or b1["columns"] != columns
            or b1["partition_columns"] != json.loads(table.partition_columns_json)
            or b1["grain_candidates"] != json.loads(table.grain_candidates_json)
        ):
            raise ValueError("B1 projection mismatch")
        key = "table:" + table.table_fqn
        if table.query_policy != "queryable":
            view["quarantine"][key] = [table.query_policy]
            continue
        nodes[key] = dict(
            id=key,
            zone="B",
            kind="table",
            sources=[],
            payload=b1,
            schema_core_hash=table.schema_core_hash,
            b1_sha256=table.b1_sha256,
        )
        _chunks(view, key, "B", table.b1_ossie_yaml, table_ref=table.table_fqn)


def _tree(session, settings, project, view):
    files = _current_files(session, project.project_id)
    adapter = _resolve_git_adapter(
        session.get_bind(), project, zone_c_git_root=settings.resolved_zone_c_git_root
    )
    if not project.git_head and not files:
        # A crash after git commit but before S06 recorded it needs reconciliation.
        # rev-list also distinguishes an unborn branch from a broken repository.
        if (adapter.repo_dir / ".git").exists():
            result = adapter._run_git(["rev-list", "-1", "--all"], check=False)
            if result.returncode or result.stdout.strip():
                raise ValueError("Unreconciled Git repository")
        if session.scalar(
            select(ZoneCCommit.commit_id)
            .where(ZoneCCommit.project_id == project.project_id)
            .limit(1)
        ):
            raise ValueError("Missing committed files")
        return {}
    if not project.git_head or adapter.get_head_sha() != project.git_head:
        raise ValueError("Unreconciled Git head")
    run = ZoneCCommitRun
    review = (
        session.execute(
            select(run.proposal_id, run.revision, run.manifest_sha256, run.evidence_sha256).where(
                run.project_id == project.project_id,
                run.commit_sha == project.git_head,
                run.status == "committed",
            )
        )
        .mappings()
        .one_or_none()
    )
    if review:
        view["commit_review"] = dict(review)
    raw = adapter.read_tree(project.git_head)
    if raw.keys() != files.keys() or (
        not raw
        and not session.scalar(
            select(ZoneCCommit.commit_id)
            .where(
                ZoneCCommit.project_id == project.project_id,
                ZoneCCommit.commit_sha == project.git_head,
                ZoneCCommit.content_sha256 == hashlib.sha256(b"").hexdigest(),
            )
            .limit(1)
        )
    ):
        raise ValueError("Unreconciled Git files")
    docs = {k: load_zone_c(k, v) for k, v in raw.items()}

    for path in docs:
        validate_zone_c_path(path)
    if next(validate_tree(docs, project.project_type), None):
        raise ValueError("Invalid native Ossie tree")
    mappings = {}
    for path in docs:
        row = files[path]
        if (
            raw[path] != row.yaml_content
            or hashlib.sha256(raw[path].encode()).hexdigest() != row.content_sha256
        ):
            raise ValueError("Invalid committed semantics")
        view.setdefault("c_file_sha256", {})[path] = row.content_sha256
        if path.startswith("mappings/"):
            mappings[path] = row.content_sha256
    view["mapping_sha256"] = hashlib.sha256(
        json.dumps(mappings, sort_keys=True).encode()
    ).hexdigest()
    return docs


def _ontology_history(session, pid, commit, revision, assets):
    """Follow approved bases while the exact definition survives in the file."""
    path = commit.file_path
    refs = {r for r, a in assets.items() if a.file_path == path}
    visited = set()
    while refs:
        if commit.commit_sha in visited or not revision:
            raise ValueError("Invalid ontology history")
        visited.add(commit.commit_sha)
        frozen, bases = reviewed_files(revision)
        file = next(f for f in frozen if f["file_path"] == path)
        previous = build_assets({path: load_strict_yaml(file["yaml_content"])}, include_yaml=False)
        refs = {r for r in refs if r in previous and previous[r].payload == assets[r].payload}
        if not refs:
            break
        yield commit, revision, refs
        replacements = [
            *json.loads(revision.evidence_items_json),
            *json.loads(revision.conflicts_json),
        ]
        refs = refs - {i.get("target_ref") for i in replacements}
        if not bases[path] or not refs:
            break
        commit, revision = session.execute(
            select(ZoneCCommit, DistillationRevision)
            .join(
                DistillationRevision,
                (DistillationRevision.project_id == ZoneCCommit.project_id)
                & (DistillationRevision.proposal_id == ZoneCCommit.proposal_id)
                & (DistillationRevision.revision == ZoneCCommit.revision),
            )
            .where(
                ZoneCCommit.project_id == pid,
                ZoneCCommit.file_path == path,
                ZoneCCommit.commit_sha == bases[path],
            )
        ).one()


def _reviewed_links(session, project_id, view, assets, allow_stale):
    """Only a committed S11 target and exact anchor can connect a mention to a C asset."""
    links = defaultdict(set)
    mentions = defaultdict(list)
    for mention in view["mentions"]:
        mentions[mention["doc_id"]].append(mention)
    files = _current_files(session, project_id)
    revisions = session.execute(
        select(ZoneCCommit, DistillationRevision)
        .outerjoin(
            DistillationRevision,
            (DistillationRevision.project_id == ZoneCCommit.project_id)
            & (DistillationRevision.proposal_id == ZoneCCommit.proposal_id)
            & (DistillationRevision.revision == ZoneCCommit.revision),
        )
        .where(
            ZoneCCommit.project_id == project_id,
            ZoneCCommit.commit_sha.in_({f.commit_sha for f in files.values()}),
        )
        .order_by(ZoneCCommit.file_path)
    ).all()
    history = []
    for commit, rev in revisions:
        path = commit.file_path
        if path not in files or files[path].commit_sha != commit.commit_sha:
            continue
        if files[path].content_sha256 != commit.content_sha256:
            raise ValueError("Commit mismatch")
        if path.startswith("ontology/") and view["policy"]["project_type"] != "warehouse":
            history.extend(_ontology_history(session, project_id, commit, rev, assets))
        else:
            history.append((commit, rev, None))
    approved = set(
        session.execute(
            select(
                DistillationDecision.proposal_id,
                DistillationDecision.revision,
                DistillationDecision.manifest_sha256,
                DistillationDecision.evidence_sha256,
            ).where(
                DistillationDecision.project_id == project_id,
                DistillationDecision.action == "approve",
                DistillationDecision.proposal_id.in_(
                    {commit.proposal_id for commit, _, _ in history}
                ),
            )
        )
    )
    reviewed = {}
    seen = set()
    for commit, rev, surviving in history:
        path = commit.file_path
        inherited = path in seen
        seen.add(path)
        if not rev or rev.manifest_sha256 != commit.manifest_sha256:
            raise ValueError("Missing review")
        if (
            commit.proposal_id,
            commit.revision,
            rev.manifest_sha256,
            rev.evidence_sha256,
        ) not in approved:
            raise ValueError("Missing approval")
        if rev.revision_id not in reviewed:
            frozen, _ = reviewed_files(rev)
            current_topics = [
                f
                for f in frozen
                if f["file_path"].endswith(".md")
                and f["file_path"] in files
                and files[f["file_path"]].commit_sha == commit.commit_sha
            ]
            if current_topics and view["policy"]["project_type"] != "warehouse":
                from semantica_agent.modules.distillation.topic_evidence import verify_topics

                try:
                    impact = verify_review_evidence(rev)
                    verify_topics(
                        session,
                        rev,
                        frozen,
                        impact,
                        active_paths={f["file_path"] for f in current_topics},
                    )
                except AppError as exc:
                    raise ValueError("Invalid topic evidence") from exc
            reviewed[rev.revision_id] = {f["file_path"]: f["content_sha256"] for f in frozen}
        if reviewed[rev.revision_id].get(path) != commit.content_sha256:
            raise ValueError("File not covered by approval")
        if view["policy"]["project_type"] == "warehouse":
            view["reviews"][path] = dict(
                commit=commit.commit_sha,
                proposal_id=rev.proposal_id,
                revision=rev.revision,
                manifest_sha256=rev.manifest_sha256,
                b_snapshot=rev.b_snapshot_ref,
                evidence_sha256=rev.evidence_sha256,
            )
            continue
        items = json.loads(rev.evidence_items_json)
        refs, conflicts = json.loads(rev.evidence_refs_json), json.loads(rev.conflicts_json)
        try:
            verify_review_evidence(rev)
        except AppError as exc:
            raise ValueError("Damaged review evidence") from exc
        in_file = (
            surviving
            if surviving is not None
            else {r for r, a in assets.items() if a.file_path == path}
        )
        # A bare evidence_ref has no target. Scope it to all surviving definitions,
        # while keeping both sides of a conflict on its explicitly reviewed asset.
        shared = _zone_a_anchors(refs, [], [])
        targeted = defaultdict(set)
        for group, is_conflict in ((items, False), (conflicts, True)):
            for entry in group:
                target = entry.get("target_ref")
                anchors_for_entry = _zone_a_anchors(
                    [], [] if is_conflict else [entry], [entry] if is_conflict else []
                )
                if not target:
                    shared.update(anchors_for_entry)
                elif target in in_file:
                    targeted[target].update(anchors_for_entry)
        anchors = shared.union(*targeted.values())
        record = dict(
            commit=commit.commit_sha,
            proposal_id=commit.proposal_id,
            revision=commit.revision,
            manifest_sha256=rev.manifest_sha256,
            b_snapshot=rev.b_snapshot_ref,
            evidence_sha256=rev.evidence_sha256,
            anchors=[list(pair) for pair in sorted(anchors)],
        )
        if not inherited:
            view["reviews"][path] = record
        else:
            review = view["reviews"][path]
            review["anchors"] = [
                list(pair) for pair in sorted(anchors.union(map(tuple, review["anchors"])))
            ]
        if surviving is not None:
            for target in sorted(surviving):
                records = view.setdefault("asset_reviews", {})
                prior = records.get(target, {})
                applicable = shared.union(targeted[target], map(tuple, prior.get("anchors", [])))
                records[target] = dict(
                    record,
                    anchors=[list(pair) for pair in sorted(applicable)],
                    definition_sha256=hashlib.sha256(
                        json.dumps(assets[target].payload, sort_keys=True).encode()
                    ).hexdigest(),
                )
        stale = set()
        for doc, version in sorted(anchors):
            if rev.a_snapshot_ref == "a_snap_empty" and not version.startswith("ver_"):
                continue
            meta = view["documents"].get(doc)
            if (
                not meta
                or meta["version_id"] != version
                or meta["event_id"] > int(rev.a_snapshot_ref.split("_")[2])
            ):
                if not allow_stale:
                    raise ValueError("Stale approved evidence")
                stale.add(doc)
        for target in in_file:
            for doc, _ in shared | targeted[target]:
                if doc in view["documents"] and doc not in stale:
                    links[target].add(doc)
        if stale:
            targets = {
                target
                for target in in_file
                if any(doc in stale for doc, _ in shared | targeted[target])
            }
            review = view["reviews"][path]
            review.update(
                stale_targets=sorted(targets.union(review.get("stale_targets", []))),
                stale_documents=sorted(stale.union(review.get("stale_documents", []))),
            )
        for item in items:
            ref, doc = item.get("target_ref"), item.get("doc_id")
            if not doc or doc in stale or doc not in view["documents"] or ref not in in_file:
                continue
            links[ref].add(doc)
            start, end = item.get("start_line"), item.get("end_line")
            if start is None and end is None:
                continue
            if (
                not start
                or not end
                or not 1 <= start <= end <= view["documents"][doc]["line_count"]
            ):
                raise ValueError("Invalid review lines")
            for mention in mentions[doc]:
                if (
                    mention["start_line"] <= end
                    and mention["end_line"] >= start
                    and (not item.get("scope") or item["scope"] == mention["applicable_scope"])
                ):
                    links[ref].add(mention["mention_id"])
    if seen != files.keys():
        raise ValueError("Unknown committed files")
    if view["policy"]["project_type"] == "warehouse":
        from .review_manifest import project_reviews

        return project_reviews(session, project_id, files, assets, view, allow_stale)
    return links


def _semantics(session, settings, project, view, nodes, allow_stale):
    docs = _tree(session, settings, project, view)
    assets = analyze(session, project, docs, view["b_version"], include_yaml=False)
    view["metric_index"] = metric_index(assets)
    links = _reviewed_links(session, project.project_id, view, assets, allow_stale)
    paragraph_reviews = defaultdict(list)
    for row in view.get("evidence_manifest", []):
        if row["section_anchor"]:
            paragraph_reviews[row["entity_ref"]].append(
                {
                    k: row[k]
                    for k in ("section_anchor", "proposal_id", "revision", "source_evidence_sha256")
                }
            )
    for ref, asset in sorted(assets.items()):
        if "deprecated" in asset.payload:
            view["quarantine"][ref] = ["已废弃：" + asset.payload["deprecated"]["reason"]]
            continue
        if asset.kind == "knowledge":
            review = view["reviews"].get(asset.file_path)
            if not review:
                raise ValueError("Missing topic approval")
            view.setdefault("topics", {})[ref] = dict(
                file_path=asset.file_path,
                content_sha256=asset.payload["content_sha256"],
                sections=asset.payload["sections"],
                paragraph_reviews=paragraph_reviews[ref],
                review_revision=review["revision"],
                proposal_id=review["proposal_id"],
                commit=review["commit"],
            )
        physical = asset.kind not in {
            "concept",
            "rule",
            "mapping",
            "scenario",
            "pending_metric",
            "knowledge",
        }
        sources = set(asset.sources) | links[ref]
        if asset.kind == "dataset":
            sources.add("table:" + asset.table_ref)
        if physical:
            view["evidence"][ref] = dict(
                file_path=asset.file_path,
                status=asset.status,
                sql_eligible=asset.sql_eligible,
                sources=sorted(sources),
                table_ref=asset.table_ref,
                column=asset.column,
                schema_core_hash=asset.schema_core_hash,
                batch_id=view["b_version"],
                payload=_own_payload(asset),
            )
            if not asset.sql_eligible:
                if asset.kind == "join" and asset.join_scope and not asset.join_proof:
                    view.setdefault("join_failures", {})[ref] = (
                        asset.payload.get("quality_report_sha256") or view["b_version"]
                    )
                view["quarantine"][ref] = sorted(asset.issues) or [asset.status]
                continue
        if asset.join_proof:
            view.setdefault("join_proofs", {})[ref] = asset.join_proof
        nodes[ref] = dict(
            id=ref,
            zone="C",
            kind=asset.kind,
            name=asset.name,
            file_path=asset.file_path,
            sources=sorted(sources),
            reverse_refs=asset.reverse_refs,
            sql_eligible=physical and asset.sql_eligible,
            payload=_own_payload(asset),
        )
        if asset.kind == "knowledge":
            lines = asset.payload["markdown"].split("\n")
            for section in asset.payload["sections"]:
                body = "\n".join(
                    lines[section["start_line"] - 1 : section["end_line"]]
                ).removesuffix("\r")
                _chunks(view, ref, "C", body, source_path=asset.file_path, **section)
            continue
    from .public_assets import definition

    for ref, node in nodes.items():
        if node["zone"] == "C" and node["kind"] != "knowledge":
            _chunks(
                view,
                ref,
                "C",
                json.dumps(definition(node, nodes), ensure_ascii=False, sort_keys=True),
            )


def compile_sources(
    session: Session, settings: Settings, project: Project, *, allow_stale: bool = False
) -> dict:
    """Return deterministic JSON or fail before any candidate can be written."""
    view = dict(
        project_id=project.project_id,
        a_version=None,
        b_version=None,
        c_commit=project.git_head or "empty_tree",
        build_contract_version="s17.5",
        templates=dict(LAYER_VERSION_MAP),
        ossie_revision=REVISION,
        mapping_sha256=None,
        scope_hash=None,
        manifest_sha256=None,
        policy={
            "version": 1,
            "dialect": project.default_dialect,
            "project_type": project.project_type,
        },
        parser_versions={
            "document": PARSER_VERSION,
            "warehouse": VERSION,
            "compiler": 1,
            "chunk_size": _CHUNK_SIZE,
        },
        documents={},
        mentions=[],
        reviews={},
        evidence={},
        quarantine={},
        graph=[],
        chunks=[],
    )
    nodes = {}
    try:
        _documents(session, project.project_id, view, nodes)
        if project.project_type == "warehouse":
            files = _current_files(session, project.project_id)
            if not (
                (files or project.git_head)
                and all(path.endswith(".md") for path in files)
                and not latest_success(session, project.project_id)
            ):
                _warehouse(session, settings, project.project_id, view, nodes)
        _semantics(session, settings, project, view, nodes, allow_stale)
        for node in nodes.values():
            node["reverse_refs"] = []
        for ref in sorted(nodes):
            node = nodes[ref]
            if node["kind"] in {"scenario", "pending_metric"}:
                node["sources"] = [s for s in node["sources"] if s in nodes]
            for source in node["sources"]:
                nodes[source]["reverse_refs"].append(ref)
            view["graph"].append(nodes[ref])
    except (StrictYamlError, KeyError, TypeError, IndexError, AttributeError) as exc:
        raise ValueError("Incomplete build input") from exc
    return view
