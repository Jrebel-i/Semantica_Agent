"""Resolve immutable file approvals and evidence-only successors by reviewed predecessor."""

import hashlib
import json
from collections import Counter, defaultdict

from sqlalchemy import func, select

from semantica_agent.core.errors import AppError
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.semantics.batch_validator import _own_payload
from semantica_agent.modules.semantics.mapping_types import build_assets
from semantica_agent.modules.semantics.models import ZoneCCommit, ZoneCFile
from semantica_agent.modules.semantics.validator import load_zone_c

from .models import DistillationDecision, DistillationProposal, DistillationRevision
from .topic_evidence import Originals, SourceSpan, signature


def digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def stale():
    return AppError.conflict("EVIDENCE_BASE_CHANGED", "定义或已审证据已变化，请核对后重新送审")


def approvals(db, pid):
    """Small fence read by both the compiler and the restricted publication role."""
    p, d, r = DistillationProposal, DistillationDecision, DistillationRevision
    return [
        dict(row)
        for row in db.execute(
            select(
                p.proposal_id,
                p.approved_revision.label("revision"),
                p.approved_by_user_id.label("user_id"),
                p.build_job_id,
                d.evidence_sha256,
                d.manifest_sha256,
                d.base_c_commit,
            )
            .join(
                d,
                (p.proposal_id == d.proposal_id)
                & (p.approved_revision == d.revision)
                & (p.project_id == d.project_id),
            )
            .join(
                r,
                (r.proposal_id == p.proposal_id)
                & (r.project_id == p.project_id)
                & (r.revision == p.current_revision),
            )
            .where(
                r.evidence_sha256 == d.evidence_sha256,
                r.base_c_commit == d.base_c_commit,
                r.manifest_sha256 == d.manifest_sha256,
                p.project_id == pid,
                p.status == "approved",
                p.commit_status == "evidence_only",
                p.current_revision == p.approved_revision,
                d.action == "approve",
                d.reviewer_user_id == p.approved_by_user_id,
            )
            .order_by(p.proposal_id)
        ).mappings()
    ]


def successors(db, pid, approved):
    from .usecases import reviewed_files, verify_review_evidence

    p = DistillationProposal
    count = db.scalar(
        select(func.count())
        .select_from(p)
        .where(p.project_id == pid, p.commit_status == "evidence_only")
    )
    if len(approved) != count:
        raise stale()
    result = {}
    if not approved:
        return result
    r = DistillationRevision
    rows = {
        (row.proposal_id, row.revision): row
        for row in db.scalars(
            select(r).where(
                r.project_id == pid, r.proposal_id.in_([a["proposal_id"] for a in approved])
            )
        )
    }
    for a in approved:
        rev = rows[a["proposal_id"], a["revision"]]
        impact = verify_review_evidence(rev)
        files, bases = reviewed_files(rev)
        if (
            rev.evidence_sha256 != a["evidence_sha256"]
            or rev.manifest_sha256 != a["manifest_sha256"]
            or rev.base_c_commit != a["base_c_commit"]
            or not impact.get("evidence_only")
            or impact["changed_keys"]
        ):
            raise stale()
        for f in files:
            path = f["file_path"]
            key = (path, bases[path], impact["evidence_parents"][path])
            if key in result:
                raise stale()
            result[key] = rev
    return result


def chain(overlays, path, sha, rev):
    seen = set()
    while next_rev := overlays.get((path, sha, rev.revision_id)):
        if next_rev.revision_id in seen:
            raise stale()
        seen.add(next_rev.revision_id)
        yield next_rev
        rev = next_rev


def latest(db, pid, file, rev):
    if not rev:
        return None
    overlays = successors(db, pid, approvals(db, pid))
    return [rev, *chain(overlays, file["file_path"], file["base_commit"], rev)][-1]


def _history(db, pid, path, sha, overlays):
    from .usecases import reviewed_files, verify_review_evidence

    c, r, d = ZoneCCommit, DistillationRevision, DistillationDecision
    visited = set()
    while sha:
        if sha in visited:
            raise stale()
        visited.add(sha)
        row = db.execute(
            select(c, r)
            .join(r, (c.proposal_id == r.proposal_id) & (c.revision == r.revision))
            .join(d, (r.proposal_id == d.proposal_id) & (r.revision == d.revision))
            .where(
                c.project_id == pid,
                r.project_id == pid,
                d.project_id == pid,
                c.file_path == path,
                c.commit_sha == sha,
                d.action == "approve",
                d.manifest_sha256 == r.manifest_sha256,
                d.evidence_sha256 == r.evidence_sha256,
                c.manifest_sha256 == r.manifest_sha256,
            )
        ).one_or_none()
        if not row:
            raise stale()
        commit, rev = row
        files, bases = reviewed_files(rev)
        file = next(f for f in files if f["file_path"] == path)
        if file["content_sha256"] != commit.content_sha256:
            raise stale()
        for current in reversed([rev, *chain(overlays, path, sha, rev)]):
            impact = verify_review_evidence(current)
            yield current, file, impact
        sha = bases[path]


def _ordered(values):
    return sorted(values, key=digest)


def _sources(rev):
    groups = defaultdict(list)
    groups[""].extend(json.loads(rev.evidence_refs_json))
    for item in json.loads(rev.evidence_items_json):
        source = {
            k: v
            for k, v in item.items()
            if k != "evidence_id" and (k != "excerpt" or not item.get("doc_id"))
        }
        groups[item.get("target_ref") or ""].append(source)
    for conflict in json.loads(rev.conflicts_json):
        groups[conflict.get("target_ref") or ""].append(conflict)
    return groups


def ledger(db, pid, path, sha, overlays, *, _memo=None, _visiting=None):
    """Replay only ancestors of this path. Never order concurrent reviews by wall clock."""
    from .usecases import reviewed_files

    memo = {} if _memo is None else _memo
    visiting = set() if _visiting is None else _visiting
    key_id = (path, sha)
    if key_id in memo:
        return memo[key_id]
    if key_id in visiting:
        return {}
    visiting.add(key_id)
    try:
        records = {}
        file_digest = None
        for rev, file, impact in reversed(list(_history(db, pid, path, sha, overlays))):
            if file_digest != file["content_sha256"]:
                doc = load_zone_c(path, file["yaml_content"])
                assets = build_assets({path: doc}, include_yaml=False)
                file_digest = file["content_sha256"]
            groups = _sources(rev)
            owned_before = {
                item for entry in records.values() for item in entry[1] if isinstance(item, str)
            }
            unresolved_str_refs = {
                item for item in groups[""] if isinstance(item, str) and item not in owned_before
            }
            if unresolved_str_refs and not impact.get("evidence_only"):
                _, bases = reviewed_files(rev)
                for other_path, other_sha in bases.items():
                    if other_path != path and other_sha:
                        other_records = ledger(
                            db, pid, other_path, other_sha, overlays, _memo=memo, _visiting=visiting
                        )
                        owned_before.update(
                            item
                            for entry in other_records.values()
                            for item in entry[1]
                            if isinstance(item, str)
                        )
                        if not (unresolved_str_refs - owned_before):
                            break
            updated = {}
            for ref, asset in assets.items():
                if asset.kind == "knowledge":
                    rows = [s for s in impact["topic_evidence"] if s["knowledge_ref"] == ref]
                    old = Counter(signature(s) for _, _, s in records.values())
                    counts = Counter(map(signature, rows))
                    prior = {
                        signature(s): entry
                        for entry in records.values()
                        for s in [entry[2]]
                        if old[signature(s)] == counts[signature(s)] == 1
                    }
                    for s in rows:
                        key = (ref, s["section_anchor"])
                        sources = _ordered(s["source_evidence_refs"])
                        previous = (
                            records.get(key)
                            if impact.get("evidence_only")
                            else prior.get(signature(s))
                        )
                        owner = previous[0] if previous and previous[1] == sources else rev
                        updated[key] = (owner, sources, s)
                else:
                    key = (ref, None)
                    definition = digest(_own_payload(asset))
                    prev = records.get(key)
                    if impact.get("evidence_only"):
                        if groups[ref]:
                            inherited = [
                                item for item in groups[""] if prev is not None and item in prev[1]
                            ]
                            sources = _ordered(inherited + groups[ref])
                        else:
                            sources = []
                    else:
                        inherited = [
                            item
                            for item in groups[""]
                            if not isinstance(item, str)
                            or item not in owned_before
                            or (prev is not None and item in prev[1])
                        ]
                        sources = _ordered(inherited + groups[ref])
                    if (
                        prev
                        and prev[2] == definition
                        and ref not in impact["affected_entities"]
                        and (not sources or prev[1] == sources)
                    ):
                        updated[key] = prev
                    else:
                        updated[key] = (rev, sources, definition)
            records = updated
        memo[key_id] = records
        return records
    finally:
        visiting.discard(key_id)


def _labels(values):
    return sorted(
        {
            f"{v['doc_id']}@{v.get('version_id')}#L{v.get('start_line')}-L{v.get('end_line')}"
            if isinstance(v, dict) and v.get("doc_id")
            else str(v)
            if isinstance(v, str)
            else digest(v)
            for v in values
        }
    )


def parents(db, project, files):
    from .topic_evidence import previous_revision

    if project.project_type != "warehouse":
        return {}
    result = {}
    for file in files:
        if not file.get("base_commit"):
            continue
        owner = previous_revision(db, project.project_id, file)
        if not owner:
            raise stale()
        result[file["file_path"]] = owner.revision_id
    return result


def check_parents(db, project, files, impact):
    if parents(db, project, files) != impact.get("evidence_parents", {}):
        raise stale()


def freeze(db, project, actor, files, impact, items, refs, conflicts, bindings):
    """Return the existing approval on a repeated submission, or freeze an exact delta."""
    pid = project.project_id
    if (
        project.project_type != "warehouse"
        or not files
        or impact["changed_keys"]
        or any(f["operation"] != "update" for f in files)
    ):
        return
    current = {
        f.file_path: f for f in db.scalars(select(ZoneCFile).where(ZoneCFile.project_id == pid))
    }
    if any(current[f["file_path"]].yaml_content != f["yaml_content"] for f in files):
        return
    require_permission(actor, "knowledge:assets", project_id=pid)
    require_permission(actor, "distill:manage", project_id=pid)
    if conflicts or any(
        ref.strip().partition("#")[0].partition("@")[0].startswith(("doc_", "doc:")) for ref in refs
    ):
        raise stale()
    originals = Originals(db, pid)
    supplied = defaultdict(list)
    manual_supplied = defaultdict(list)
    for item in items:
        if not item.get("target_ref"):
            raise stale()
        if item.get("source_type") != "zone_a":
            source = {k: v for k, v in item.items() if k != "evidence_id"}
            group = supplied[item["target_ref"], None]
            if source in group:
                raise stale()
            group.append(source)
            manual_supplied[item["target_ref"], None].append(source)
            continue
        try:
            span = SourceSpan(**{k: item.get(k) for k in SourceSpan.model_fields})
        except ValueError as exc:
            raise stale() from exc
        originals.read(span)
        # Keep the locator only. Source text must be reread under current authorization.
        item["excerpt"] = ""
        source = {k: v for k, v in item.items() if k not in {"evidence_id", "excerpt"}}
        group = supplied[item["target_ref"], None]
        if source in group:
            raise stale()
        group.append(source)
    if refs:
        if not any(key[1] is None for key in supplied):
            raise stale()
    requested = set(supplied) | {(b.knowledge_ref, b.section_anchor) for b in bindings}
    owners = set()
    used_refs = set()
    for row in impact.get("topic_evidence", []):
        supplied[row["knowledge_ref"], row["section_anchor"]] = row["source_evidence_refs"]
    changes = []
    overlays = successors(db, pid, approvals(db, pid))
    for f in files:
        path, sha = f["file_path"], f["base_commit"]
        for key, (owner, before, definition) in ledger(db, pid, path, sha, overlays).items():
            if not requested or key in requested:
                owners.add((owner.proposal_id, owner.revision))
            if key not in supplied:
                continue
            if key[1] is None:
                if any(src not in before for src in manual_supplied.get(key, ())):
                    raise stale()
                for ref in refs:
                    if ref in before:
                        supplied[key].append(ref)
                        used_refs.add(ref)
            after = _ordered(supplied.pop(key))
            if not after:
                raise stale()
            if before != after:
                changes.append(
                    dict(
                        entity_ref=key[0],
                        section_anchor=key[1],
                        definition_sha256=definition["content_sha256"] if key[1] else definition,
                        previous_proposal_id=owner.proposal_id,
                        previous_revision=owner.revision,
                        added=_labels([v for v in after if v not in before]),
                        removed=_labels([v for v in before if v not in after]),
                    )
                )
    if supplied or (set(refs) - used_refs):
        raise stale()
    if not changes:
        for row in impact.get("topic_evidence", []):
            for source in row["source_evidence_refs"]:
                current, _ = originals.read(
                    SourceSpan(**{k: source[k] for k in SourceSpan.model_fields})
                )
                if current != source:
                    raise stale()
        if len(owners) != 1:
            raise AppError.conflict(
                "EVIDENCE_MULTIPLE_OWNERS", "目标依据分属多份审批，请按审批修订分别核对"
            )
        proposal_id, revision = owners.pop()
        proposal = db.get(DistillationProposal, proposal_id)
        if proposal.current_revision != revision:
            raise stale()
        return proposal
    impact.update(evidence_only=True, evidence_changes=changes)


def evidence_base(db, pid, release, head):
    from semantica_agent.modules.builds.usecases import current_id
    from semantica_agent.modules.projects.models import Project

    if current_id(db, pid) != release or db.get(Project, pid).git_head != head:
        return None
    return digest([pid, release, head, approvals(db, pid)])


def check_release(db, project, payload):
    if not payload.evidence_base_sha256 or payload.evidence_base_sha256 != evidence_base(
        db, project.project_id, payload.evidence_release_id, project.git_head
    ):
        raise stale()


def release_files(db, project, actor, payload):
    from semantica_agent.modules.builds.policy import baseline
    from semantica_agent.modules.builds.usecases import current_id

    from .usecases import FileChangeInput

    pid = project.project_id
    require_permission(actor, "distill:manage", project_id=pid)
    require_permission(actor, "knowledge:assets", project_id=pid)
    if (
        payload.source != "manual"
        or project.project_type != "warehouse"
        or payload.files
        or payload.unassigned_metric
        or current_id(db, pid) != payload.evidence_release_id
    ):
        raise stale()
    view = baseline(db, pid, payload.evidence_release_id)
    check_release(db, project, payload)
    if project.git_head != view["c_commit"]:
        raise stale()
    paths = {node["id"]: node["file_path"] for node in view["graph"] if node["zone"] == "C"}
    refs = {item.target_ref for item in payload.evidence_items} | {
        b.knowledge_ref for b in payload.topic_bindings
    }
    if not refs or not refs <= paths.keys():
        raise stale()
    targets = {paths[ref] for ref in refs}
    return [
        FileChangeInput(file_path=f.file_path, operation="update", yaml_content=f.yaml_content)
        for f in db.scalars(
            select(ZoneCFile)
            .where(ZoneCFile.project_id == pid, ZoneCFile.file_path.in_(targets))
            .order_by(ZoneCFile.file_path)
        )
    ]


def require_publish_mode(delivery_mode):
    if delivery_mode != "approve_publish":
        raise AppError.conflict("EVIDENCE_ONLY_REQUIRES_PUBLISH_MODE", "纯证据仅支持批准并发布")


def enqueue(db, proposal, rev, now, *, delivery_mode="approve_publish"):
    require_publish_mode(delivery_mode)
    from semantica_agent.modules.jobs.usecases import SubmitJobInput, submit_job_in_session

    job = submit_job_in_session(
        db,
        SubmitJobInput(
            project_id=rev.project_id,
            kind="s07_build",
            dedupe_key=f"evidence:{rev.proposal_id}:{rev.revision}",
            input_version=rev.evidence_sha256,
            payload=dict(
                project_id=rev.project_id,
                proposal_id=rev.proposal_id,
                revision=rev.revision,
                base_commit_sha=rev.base_c_commit,
                evidence_sha256=rev.evidence_sha256,
                manifest_sha256=rev.manifest_sha256,
            ),
        ),
        user_id=proposal.approved_by_user_id,
        now=now,
    )
    proposal.build_job_id = job.job_id
    proposal.commit_status = "evidence_only"
    try:
        with db.begin_nested():
            from .evolution.verification import enqueue_project_alignment

            enqueue_project_alignment(db, rev.project_id)
    except Exception:
        pass


def check_base(project, actor, rev, impact):
    for permission in ("distill:manage", "knowledge:assets", "builds:manage"):
        require_permission(actor, permission, project_id=project.project_id)
    if project.git_head != rev.base_c_commit or impact["changed_keys"]:
        raise stale()
