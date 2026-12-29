"""Project-locked negative evidence. Only sealed releases carry positive proofs."""

import json
import re
from collections import defaultdict, deque
from contextlib import contextmanager
from hashlib import sha256
from uuid import uuid4

from sqlalchemy import event, select

from semantica_agent.db.engine import database_session, read_snapshot

from .diff import B_HISTORICAL_CAUSES, _walk, reason_code
from .models import RuntimeDisable
from .visibility import effective_recall, recall_enabled, source_failures

LABELS = {
    "business_conflict": "业务口径冲突",
    "missing_exception": "必要例外未落实",
    "deprecated": "指标废弃",
    "source_withdrawn": "项目来源已撤回",
    "evidence_damaged": "证据损坏或授权失效",
    "b1_missing_column": "B1 缺列",
    "b1_type_drift": "B1 类型漂移",
    "b2_lineage_changed": "B2 血缘变化",
    "b3_transform_changed": "B3 加工变化",
    "physical": "物理依赖失效",
    "grain_proof": "粒度声明失效",
    "join_proof": "关联证明失效",
    "unknown": "影响范围待人工复核",
}


LOCAL_CAUSES = {"business_conflict", "missing_exception", "deprecated", "unknown"}


_TABLE_DIAGNOSTICS = {
    "删除表，原引用悬空",
    "查询权限变化",
    "分区变化",
    "主键变化",
    "分区证明变化",
}

_COLUMN_CHANGE = re.compile(r"\w+ (?:可空性|分区状态|位置)变化")
_RECHECK = re.compile(r"B 区待重验 · [\w-]+(?:\.[\w-]+)*(?: · (.+))?")

_B_DIAGNOSTICS = (
    "未通过校验",
    "不可用于生成 SQL",
    "缺少经证明的物理粒度",
    "B 区依赖范围未知",
    "B1 未找到原物理列",
    "B1 列类型",
    "当前 B1",
    "B1 分区或候选粒度键",
    "数据集粒度与 B1 键不一致",
    "B1 存在未确定的分区列",
    "未映射 B1 分区列",
)


def _classification(item):
    if isinstance(item, str):
        item = {"cause_code": "unknown", "reason": item}
    code = item.get("cause_code")
    reason = item.get("reason") or ""
    if code in B_HISTORICAL_CAUSES:
        return "b_historical"
    # The old diff also tagged B1 grain drift as grain_proof. A declaration's
    # identity takes precedence over the historical diagnostic text.
    recheck = _RECHECK.fullmatch(reason)
    detail = recheck.group(1) if recheck else reason
    if (
        code in {"unknown", "physical", "grain_proof"}
        and not item.get("confirmed_at")
        and detail == "粒度变化"
    ):
        if item.get("table_fqn") or item.get("declaration_id"):
            return "governance_preserved"
        return "b_historical"
    if code in {"unknown", "physical"} and not item.get("confirmed_at"):
        if (
            detail is None
            # Pre-split physical rows used this placeholder when no subtype was known.
            or (code == "physical" and recheck and detail == "旧原因未分类")
            or detail in _TABLE_DIAGNOSTICS
            or _COLUMN_CHANGE.fullmatch(detail)
            or reason_code(detail) in B_HISTORICAL_CAUSES
            or any(s in detail for s in _B_DIAGNOSTICS)
        ):
            return "b_historical"
        return "unclassified_review"
    if code in LOCAL_CAUSES or code in {
        "source_withdrawn",
        "evidence_damaged",
        "grain_proof",
        "join_proof",
    }:
        return "governance_preserved"
    return "unclassified_review"


def _legacy_plan(db, project_id, *, apply):
    groups = {"b_historical": [], "governance_preserved": [], "unclassified_review": []}
    query = select(RuntimeDisable).filter_by(project_id=project_id).order_by(RuntimeDisable.ref)
    if apply:
        query = query.with_for_update().execution_options(populate_existing=True)
    for row in db.scalars(query):
        items = json.loads(row.reasons)
        if not isinstance(items, list):
            raise ValueError("Invalid disable ledger")
        keep = []
        for item in items:
            category = _classification(item)
            key = item.get("id") if isinstance(item, dict) else None
            if not key:
                # Pre-S17 text has no durable key. Never depend on the current release here.
                key = sha256(
                    json.dumps(
                        [project_id, row.ref, row.source_job_id, item], sort_keys=True
                    ).encode()
                ).hexdigest()
            groups[category].append({"ref": row.ref, "id": key})
            if category != "b_historical":
                keep.append(item)
        if apply and len(keep) != len(items):
            if keep:
                row.reasons = json.dumps(keep, ensure_ascii=False, sort_keys=True)
            else:
                db.delete(row)
    return groups


def classify_legacy_disables(db, project_id):
    """Inventory individual identities without changing the project or its ledger."""
    return _legacy_plan(db, project_id, apply=False)


def prune_b_historical_disables(db, project_id, dry_run=True):
    """Apply and audit under the project lock. The caller owns the transaction."""
    from ..iam.usecases import _record_audit, _utc_now
    from ..warehouse.publication import lock_project

    if dry_run is not False:
        return classify_legacy_disables(db, project_id)
    lock_project(db, project_id)
    groups = _legacy_plan(db, project_id, apply=True)
    removed, preserved, review = map(len, groups.values())
    _record_audit(
        db,
        action="prune_b_historical_disables",
        outcome="success",
        project_id=project_id,
        request_id=uuid4().hex,
        now=_utc_now(),
        reason_code=f"removed={removed},preserved={preserved},review={review}",
        target_id=sha256(json.dumps(groups["b_historical"], sort_keys=True).encode()).hexdigest(),
    )
    db.flush()
    db.info.get("impact_snapshot", {}).pop(("disables", project_id), None)
    return groups


def definition(view, ref):
    review = view.get("asset_reviews", {}).get(ref)
    if review:
        return review["definition_sha256"]
    if ref in view.get("topics", {}):
        return view["topics"][ref]["content_sha256"]
    payload = view["evidence"].get(ref, {}).get("payload", [ref, view["b_version"]])
    return sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def execution_digest(view, ref):
    payload = view["evidence"][ref]["payload"]
    keys = (
        "expression",
        "required_filters",
        "metric_variants",
        "depends_on_metrics",
        "dimension_roles",
    )
    return sha256(json.dumps([payload.get(k) for k in keys], sort_keys=True).encode()).hexdigest()


def cause(view, ref, code, trigger, detail=None):
    version = definition(view, ref)
    key = [view["project_id"], ref, version, code, trigger]
    return dict(
        id=sha256(json.dumps(key).encode()).hexdigest(),
        ref=ref,
        definition_sha256=version,
        cause_code=code,
        trigger_evidence=trigger,
        reason=detail or LABELS[code],
    )


def entries(db, view):
    pid = view["project_id"]
    # Only a fixed read snapshot shares rows. Legacy causes still depend on the view.
    records = db.info.get("impact_snapshot", {})
    key = "disables", pid
    if key not in records:
        row = RuntimeDisable
        records[key] = db.execute(
            select(row.ref, row.source_job_id, row.reasons).filter_by(project_id=pid)
        ).all()
    result = {}
    for row in records[key]:
        for item in json.loads(row.reasons):
            if _classification(item) == "b_historical":
                continue
            if isinstance(item, str):
                # Pre-S17 rows had no recovery proof. Keep them fenced for review.
                item = cause(view, row.ref, "unknown", row.source_job_id + ":" + item, item)
            elif item.get("cause_code") == "physical":
                # The historical id (also the recovery proof key) is immutable.
                item["cause_code"] = reason_code(item["reason"])
            result[item["id"]] = item
    return result


def _group(rows, key):
    groups = defaultdict(list)
    for row in rows:
        groups[row[key]].append(row)
    return groups


def save(db, build, items):
    if not items:
        return
    # Writers hold the project lock. Fetch existing identities together so
    # saving a damaged batch does not check for each key in a separate query.
    pid = build.project_id
    existing = db.scalars(select(RuntimeDisable).filter_by(project_id=pid))
    current = {row.ref: row for row in existing}
    active = [item for item in items.values() if _classification(item) != "b_historical"]
    for ref, values in _group(active, "ref").items():
        row = current.get(ref)
        if row is None:
            row = RuntimeDisable(project_id=pid, ref=ref)
            db.add(row)
        else:
            # Only the audited migration removes historical records from storage.
            values.extend(
                i for i in json.loads(row.reasons) if _classification(i) == "b_historical"
            )
        row.source_job_id = build.job_id
        row.reasons = json.dumps(values, ensure_ascii=False, sort_keys=True)


def grain_invalidated(db, declaration):
    """Persist current impacts under the same lock as revocation or supersession."""
    from ..warehouse.grain import grain_reason
    from .models import Build, CurrentRelease
    from .policy import baseline

    pid = declaration.project_id
    pointer = db.get(CurrentRelease, pid)
    if not pointer:
        return
    view = baseline(db, pid, pointer.release_id)
    proof = view.get("grain_proofs", {}).get(declaration.table_fqn)
    if not proof or proof.get("declaration_id") != declaration.declaration_id:
        return
    build = db.scalar(select(Build).filter_by(project_id=pid, release_id=pointer.release_id))
    items = entries(db, view)
    for ref in proof["affected_refs"]:
        reason = grain_reason(pid, proof, ref)
        item = cause(view, ref, "grain_proof", reason, reason)
        item["table_fqn"] = declaration.table_fqn
        items[item["id"]] = item
    save(db, build, items)
    db.flush()


def imported_batch(db, batch):
    """Import hook retained for S05. Live physical checks require no ledger write."""


def changes(previous, candidate, delta):
    for ref, reasons in delta["disabled"].items():
        # Only independent governance decisions and proof failures are durable.
        joins = delta.get("proof_failures", {}).get(ref, {})
        if ref in joins:
            yield cause(
                previous, ref, "join_proof", joins[ref], "、".join(candidate["quarantine"][ref])
            )
        for reason in reasons:
            if reason.startswith("A 区"):
                code, trigger = "source_withdrawn", candidate["a_version"]
            elif reason.startswith("已废弃") or reason == "原语义引用已删除":
                code, trigger = "deprecated", candidate["c_commit"]
            else:
                continue
            item = cause(previous, ref, code, f"{trigger} · {reason}", reason)
            if code == "source_withdrawn":
                target = reason.partition(" · ")[2]
                item["source_digest"] = (
                    previous.get("asset_reviews", {}).get(target, {}).get("source_evidence_sha256")
                )
            yield item


def publication_proofs(db, previous, candidate, delta):
    """Run identically at submission and worker revalidation, including new findings."""
    items = entries(db, previous)
    for item in changes(previous, candidate, delta):
        items.setdefault(item["id"], item)
    accepted = {}
    inherited = {}
    by_ref = None
    for key, item in items.items():
        ref = item["ref"]
        evidence = candidate["evidence"].get(ref, {})
        old = previous.get("recovery_proofs", {}).get(key)
        review = candidate.get("asset_reviews", {}).get(ref, {})
        code = item["cause_code"]
        if code == "evidence_damaged":
            if by_ref is None:
                by_ref = _group(candidate["evidence_manifest"], "entity_ref")
            records = by_ref.get(ref)
            if records and not damaged_approvals(item, records):
                accepted[key] = dict(
                    definition=definition(candidate, ref), basis=candidate["evidence_sha256"]
                )
            continue
        if (
            code in LOCAL_CAUSES
            and not old
            and ref in candidate["evidence"]
            and (
                applies(previous, item)
                or previous.get("pending_disables", {}).get(key) == definition(previous, ref)
            )
        ):
            # Carry an unresolved decision forward only along its own release lineage.
            if definition(candidate, ref) != item["definition_sha256"]:
                inherited[key] = definition(candidate, ref)
        if code == "grain_proof" and item.get("table_fqn"):
            proof = candidate.get("grain_proofs", {}).get(item["table_fqn"])
            table_key = "table:" + item["table_fqn"]
            if (
                proof
                and (ref in proof["affected_refs"] or (ref == table_key and proof["affected_refs"]))
                and not applies(candidate, item)
            ):
                accepted[key] = dict(
                    definition=definition(candidate, ref), basis=proof["grain_digest"]
                )
            continue
        if ref in candidate["quarantine"] or not evidence.get("sql_eligible"):
            continue
        if old and old["definition"] == definition(candidate, ref):
            accepted[key] = old
            continue
        if item["cause_code"] == "source_withdrawn":
            target = item["reason"].partition(" · ")[2]
            renewed = candidate.get("asset_reviews", {}).get(target)
            if (
                renewed
                and renewed.get("source_evidence_sha256")
                and renewed["source_evidence_sha256"] != item.get("source_digest")
                and renewed["anchors"]
                and not any(
                    target in r.get("stale_targets", []) for r in candidate["reviews"].values()
                )
            ):
                accepted[key] = dict(
                    definition=definition(candidate, ref), basis=renewed["evidence_sha256"]
                )
            continue
        proof = item.get("review")
        join = candidate.get("join_proofs", {}).get(ref)
        if (
            item["cause_code"] == "join_proof"
            and join
            and join["report_sha256"] != item["trigger_evidence"]
            and review
            and candidate["b_version"] == join["scope"]["batch_id"]
        ):
            accepted[key] = dict(definition=definition(candidate, ref), basis=join["report_sha256"])
            continue
        if (
            proof
            and proof["commit"]
            in (
                candidate["c_commit"],
                candidate["reviews"].get(evidence.get("file_path"), {}).get("commit"),
            )
            and proof["proposal"] == review.get("proposal_id")
            and proof["revision"] == review["revision"]
            and review["definition_sha256"] != item["definition_sha256"]
            and (
                item["cause_code"] == "deprecated"
                or execution_digest(candidate, ref) != item["execution"]
            )
        ):
            accepted[key] = dict(
                definition=definition(candidate, ref),
                basis=f"{proof['commit']} · {review['evidence_sha256']}",
            )
    # Unresolved local causes must follow the release lineage even if only description changes.
    pending = {key: value for key, value in inherited.items() if key not in accepted}
    if pending:
        candidate["pending_disables"] = pending
    if accepted:
        candidate["recovery_proofs"] = accepted


def carry_pending(db, previous, candidate):
    """Preserve unresolved local disables across non-comparable full rebuilds."""
    if not previous:
        return
    pending = {}
    for key, item in entries(db, previous).items():
        ref = item["ref"]
        if (
            item["cause_code"] in LOCAL_CAUSES
            and key not in previous.get("recovery_proofs", {})
            and ref in candidate["evidence"]
            and (
                applies(previous, item)
                or previous.get("pending_disables", {}).get(key) == definition(previous, ref)
            )
            and definition(candidate, ref) != item["definition_sha256"]
        ):
            pending[key] = definition(candidate, ref)
    if pending:
        candidate["pending_disables"] = pending


def dependencies(view):
    edges = defaultdict(set)
    metrics = {ref for ref in view["evidence"] if ref.startswith("metric:")}
    incoming = dict.fromkeys(metrics, 0)
    for ref, node in view["evidence"].items():
        data = node.get("payload", {})
        sources = set(node["sources"])
        if ref in metrics:
            sources.update(data.get("depends_on_metrics", []))
            sources.update(data.get("expression_dependencies", []))
            replacement = data.get("deprecated", {}).get("replacement_ref")
            if replacement:
                sources.add(replacement)
        for parent in sources:
            if parent.startswith("knowledge:"):
                continue
            edges[parent].add(ref)
            if ref in metrics and parent.startswith("metric:"):
                incoming[ref] += 1
    # Unconsumed nodes are cycles, missing dependencies or their downstream users.
    ready = deque(ref for ref, count in incoming.items() if not count)
    while ready:
        for child in edges[ready.popleft()] & metrics:
            incoming[child] -= 1
            if not incoming[child]:
                ready.append(child)
    # Missing parents never enter the queue, so their edge counts remain positive.
    return edges, {ref for ref, count in incoming.items() if count}


def damaged_approvals(item, records):
    return any(
        [r["proposal_id"], r["revision"]] in item["approvals"]
        for r in records
        if r["entity_ref"] == item["ref"]
    )


def applies(view, item, by_ref=None):
    if item["cause_code"] == "grain_proof" and item.get("table_fqn"):
        from ..warehouse.grain import grain_reason

        proof = view.get("grain_proofs", {}).get(item["table_fqn"])
        table_key = "table:" + item["table_fqn"]
        affected = proof.get("affected_refs", ()) if proof else ()
        if (
            not proof
            or not proof.get("grain_digest")
            or (item["ref"] not in affected and not (item["ref"] == table_key and affected))
        ):
            return True
        if proof.get("source") == "verified_b1":
            return False
        if proof.get("source", "verified_declaration") != "verified_declaration" or not proof.get(
            "declaration_id"
        ):
            return True
        return item["trigger_evidence"] == grain_reason(view["project_id"], proof, item["ref"])
    if item["cause_code"] == "unknown" and not item.get("confirmed_at"):
        return True
    if item["cause_code"] in LOCAL_CAUSES:
        version = definition(view, item["ref"])
        return version == item["definition_sha256"]
    if item["cause_code"] == "evidence_damaged":
        records = (
            view.get("evidence_manifest", ()) if by_ref is None else by_ref.get(item["ref"], ())
        )
        return damaged_approvals(item, records)
    return True


def remember_damage(db, pid, seal, items):
    from ..warehouse.publication import lock_project
    from .models import Build
    from .policy import verified_manifest

    lock_project(db, pid)
    build = db.execute(
        select(Build.project_id, Build.job_id, Build.manifest, Build.published_digest).filter_by(
            project_id=pid, stage="published", published_digest=seal
        )
    ).first()
    current = entries(db, verified_manifest(build))
    before = len(current)
    for item in items:
        current.setdefault(item["id"], item)
    if len(current) > before:
        save(db, build, current)
        db.flush()
    return current


def _damage_committed(db):
    # A savepoint may have rolled back findings even when the outer transaction commits.
    if not db.in_nested_transaction() and not db.info.get("damage_in_savepoint"):
        db.info["pending_evidence_damage"].clear()


def _finish_damage(db, transaction):
    if transaction.parent is not None:
        return
    db.info.pop("damage_in_savepoint", None)
    pending = db.info["pending_evidence_damage"]
    if pending:
        # Only the original evidence findings survive a rejected action or read-only close.
        # The old connection and its locks have been released before we re-read the ledger.
        db.info["pending_evidence_damage"] = {}
        with database_session(db.get_bind()) as writer, writer.begin():
            for (pid, seal), items in pending.items():
                remember_damage(writer, pid, seal, items)


def _record_damage(db, view, damage):
    from .policy import digest

    # Capture the seal before a caller can restrict the in-memory SQL projection.
    pid = view["project_id"]
    seal = digest(json.dumps(view, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
    if "pending_evidence_damage" not in db.info:
        db.info["pending_evidence_damage"] = {}
        event.listen(db, "after_commit", _damage_committed)
        event.listen(db, "after_transaction_end", _finish_damage)
    if db.in_nested_transaction():
        db.info["damage_in_savepoint"] = True
    db.info["pending_evidence_damage"].setdefault((pid, seal), []).extend(damage)
    if "impact_snapshot" not in db.info:
        return remember_damage(db, pid, seal, damage)


@contextmanager
def impact_snapshot(engine):
    """Keep damage found during a fixed read, including reads rejected as unavailable."""
    with read_snapshot(engine) as session:
        session.info["impact_snapshot"] = {}
        try:
            yield session
        finally:
            session.info.pop("impact_snapshot")


def impacts(db, view, failures=None, *, online_recall=None):
    edges, unknown = dependencies(view)
    rows = entries(db, view)
    # Several releases can share a Git commit. Keep earlier findings visible within this read.
    for (pid, _), findings in db.info.get("pending_evidence_damage", {}).items():
        if pid == view["project_id"]:
            for item in findings:
                rows.setdefault(item["id"], item)
    if failures is None:
        if online_recall is None:
            online_recall = effective_recall(db, view)
        failures = source_failures(db, view, online_recall=online_recall)
    by_ref = None
    damage = []
    transient = {}
    for ref, findings in failures.items():
        for code, trigger in findings:
            if code == "evidence_damaged":
                if by_ref is None:
                    by_ref = _group(view["evidence_manifest"], "entity_ref")
                approvals = [
                    [r["proposal_id"], r["revision"]]
                    for r in by_ref.get(ref, ())
                    if trigger in (r["source_evidence_sha256"], r["evidence_sha256"])
                ]
                owner = sha256(json.dumps(sorted(approvals)).encode()).hexdigest()
                item = cause(view, ref, code, f"{trigger} · {owner}")
                item["approvals"] = approvals
                if item["id"] not in rows:
                    damage.append(item)
            else:
                item = cause(view, ref, code, trigger)
            transient[item["id"]] = item
    if damage:
        rows.update(_record_damage(db, view, damage) or {})
    rows.update(transient)
    for ref in unknown:
        item = cause(view, ref, "unknown", view["c_commit"])
        rows[item["id"]] = item
    result = defaultdict(list)
    for key, item in sorted(rows.items()):
        # A partially reviewed release seals the remaining findings against its own digest.
        pending = view.get("pending_disables", {}).get(key)
        if pending and item["cause_code"] in LOCAL_CAUSES:
            item = dict(item, definition_sha256=pending)
        proof = view.get("recovery_proofs", {}).get(key) if key not in transient else None
        if not proof and by_ref is None and item["cause_code"] == "evidence_damaged":
            by_ref = _group(view.get("evidence_manifest", ()), "entity_ref")
        if not proof and not applies(view, item, by_ref):
            continue
        root = item["ref"]
        # Each grain finding already belongs to exactly one frozen downstream reference.
        targets = {root} if item["cause_code"] == "grain_proof" else _walk(edges, [root])
        if item["cause_code"] == "unknown" and item.get("confirmed_at"):
            # Bound unresolved impact to the reviewed model and its consumers.
            model = view["evidence"].get(root, {}).get("payload", {}).get("model")
            targets |= _walk(
                edges,
                [
                    r
                    for r, n in view["evidence"].items()
                    if r.startswith("metric:") and (not model or n["payload"].get("model") == model)
                ],
            )
        for target in sorted(targets):
            result[target].append(
                {k: v for k, v in item.items() if k != "review"}
                | dict(recovery_basis=proof["basis"] if proof else None)
            )
    return result


def commit_blocks(db, pid, sha, assets):
    """A commit cannot disambiguate evidence-only releases. Intersect topic visibility."""
    from .models import Build, CurrentRelease
    from .policy import baseline, verified_manifest

    current = db.get(CurrentRelease, pid)
    live = None if current else False
    selected = None
    blocked = {}
    topics = {ref for ref, asset in assets.items() if asset.kind == "knowledge"}
    visible = None
    releases = (
        select(Build.release_id, Build.manifest, Build.published_digest)
        .filter_by(project_id=pid, c_commit=sha, stage="published")
        .execution_options(yield_per=16)
    )
    for row in db.execute(releases):
        view = verified_manifest(row)
        pinned = recall_enabled(view)
        is_current = current and row.release_id == current.release_id
        if pinned and live is None:
            live = is_current or recall_enabled(baseline(db, pid, current.release_id))
        restrictions = active_blocks(db, view, online_recall=pinned and live)
        if visible is None:
            visible = topics.copy()
        visible.intersection_update(view.get("topics", {}))
        visible.difference_update(restrictions)
        if is_current:
            selected, blocked = view, restrictions
    # Commit-only reads have no approved publication to attest an unpublished topic.
    return selected, blocked, topics - (visible or set())


def active_blocks(db, view, failures=None, *, online_recall=None):
    return blocking_reasons(impacts(db, view, failures, online_recall=online_recall))


def blocking_reasons(report):
    return {
        ref: reasons
        for ref, items in report.items()
        if (reasons := sorted({i["reason"] for i in items if not i["recovery_basis"]}))
    }
