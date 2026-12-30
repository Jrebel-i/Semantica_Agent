"""Select targets from the published manifest. Evidence always spans the authorized release."""

from datetime import datetime
from functools import cache
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import JSON, DateTime, Index, String, UniqueConstraint, select
from sqlalchemy.orm import Mapped, mapped_column

from semantica_agent.core.errors import AppError
from semantica_agent.db.base import Base
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.documents.models import ZoneADocument
from semantica_agent.modules.iam.usecases import _utc_now
from semantica_agent.modules.operations.model_policy import read_policy_snapshot

from . import evidence_ledger as ledger
from . import frozen_sources
from .evidence_sources import enrich_authorized_occurrences, pin_sources, reauthorize
from .models import DistillationProposal
from .synthesis_control import _latest, _transition, project_lock
from .synthesis_records import digest
from .synthesis_review import clear_run_blocker, set_run_blocker
from .target_triage import (
    NAVIGATION_ONLY,
    PHYSICAL_ONLY,
    TRIAGE_VERSION,
    target_key,
    triage_targets,
)


class Task(Base):
    __tablename__ = "distillation_synthesis_tasks"
    __table_args__ = (
        UniqueConstraint("project_id", "user_id", "key"),
        Index("ix_synthesis_created", "project_id", "created_at"),
    )
    task_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64))
    user_id: Mapped[str] = mapped_column(String(64))
    key: Mapped[str] = mapped_column(String(128))
    request_digest: Mapped[str] = mapped_column(String(64))
    mode: Mapped[str] = mapped_column(String(16))
    frozen: Mapped[dict] = mapped_column(JSON)
    dependencies: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utc_now)


class MigrationScope(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    mode: Literal["full", "incremental", "selected"]
    doc_ids: list[str] = Field(default_factory=list, max_length=1000)
    folder_path: str | None = Field(default=None, max_length=256)
    target: str | None = Field(default=None, min_length=1, max_length=256)
    baseline_task_id: str | None = Field(default=None, max_length=32)
    proposal_id: str | None = Field(default=None, max_length=40)
    expected_revision: int | None = Field(default=None, ge=1)


class StartMigration(MigrationScope):
    preview_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    idempotency_key: str = Field(pattern=r"^[a-zA-Z0-9._:-]{1,128}$")


class MigrationPreview(BaseModel):
    preview_digest: str
    release_id: str
    backend: str
    target_documents: int
    evidence_documents: int
    target_count: int
    targets: list[str]
    batch_limit: int = 6
    input_limit: int
    output_limit: int


class MigrationReceipt(BaseModel):
    task_id: str


def _eligible_terms(documents, target=None):
    # Share only the key computation. A document keeps its own triage decisions.
    key_for = cache(target_key)
    for doc in documents:
        decisions = {
            item["target_key"]: item.get("disposition")
            for item in doc.get("_d4_triage", ())
            if isinstance(item, dict) and item.get("target_key")
        }
        for term in doc["terms"]:
            if target is None or term.casefold() == target:
                if decisions.get(key_for(term)) not in (PHYSICAL_ONLY, NAVIGATION_ONLY):
                    yield term


def _dependency_identity(doc):
    return {key: doc.get(key) for key in ("version", "sha", "terms")}


def _apply_target_triage(docs, mentions, terms=None):
    if terms is None:
        terms = {term for doc in docs.values() for term in doc["terms"]}
    decisions = triage_targets(terms, mentions)
    keys = {term: target_key(term) for term in decisions}
    local_ids: dict[tuple[str, str], list[str]] = {}
    for mention in mentions:
        doc_id = mention.get("doc_id")
        term_key = str(mention.get("normalized_term", "")).strip().casefold()
        mention_id = mention.get("mention_id")
        if doc_id and term_key and mention_id:
            local_ids.setdefault((doc_id, term_key), []).append(str(mention_id))
    for doc_id, doc in docs.items():
        entries = []
        for term in doc["terms"]:
            if term not in decisions:
                continue
            ids = sorted(set(local_ids.get((doc_id, term.casefold()), ())))
            entries.append(decisions[term].as_local_dict(keys[term], ids))
        doc["_d4_triage"] = entries
    return decisions


def conflict():
    return AppError.conflict("SYNTHESIS_SCOPE_CHANGED", "范围或基准不可用，请重新预览或全量核对")


def authorize(db, pid, user):
    project_lock(db, pid, user)


def linked(db, pid, scope, frozen, user):
    if scope.proposal_id is None and scope.expected_revision is None:
        return None
    row = db.scalar(
        select(DistillationProposal)
        .filter_by(project_id=pid, proposal_id=scope.proposal_id)
        .with_for_update()
    )
    if (
        not row
        or row.current_revision != scope.expected_revision
        or row.status != "pending_review"
        or not scope.target
        or row.source not in {"correction", "conversation", "coldstart", "gaps", "b_zone_alignment"}
    ):
        raise conflict()
    if db.scalar(
        select(ledger.Run.run_id).filter_by(project_id=pid, proposal_id=row.proposal_id).limit(1)
    ):
        raise AppError.conflict(
            "SYNTHESIS_ALREADY_LINKED", "提案已关联执行，请从迁移任务继续或重分析"
        )
    from .regeneration_sources import verify_link

    verify_link(db, row, frozen, user)
    return row


def _selected_documents(db, pid, scope, docs):
    current = set(docs)
    if scope.mode == "selected":
        if scope.baseline_task_id is not None:
            raise conflict()
        selected = set(scope.doc_ids)
        if not selected <= current:
            raise conflict()
        if scope.folder_path is not None:
            folder = scope.folder_path.rstrip("/")
            selected.update(
                doc
                for doc, path in db.execute(
                    select(ZoneADocument.doc_id, ZoneADocument.folder_path).filter_by(
                        project_id=pid
                    )
                )
                if doc in current and (path == folder or path.startswith(folder + "/"))
            )
        if scope.target and not scope.doc_ids and scope.folder_path is None:
            selected = current
        if not selected:
            raise conflict()
    else:
        if scope.doc_ids or scope.folder_path is not None or scope.target:
            raise conflict()
        selected = current
    return selected


def _select_targets(db, pid, scope, docs, frozen, *, expected_docs=None):
    selected = _selected_documents(db, pid, scope, docs)
    if expected_docs is not None and selected != expected_docs:
        raise conflict()
    if scope.mode == "incremental":
        current = selected
        prior = db.scalar(select(Task).filter_by(task_id=scope.baseline_task_id, project_id=pid))
        if (
            not prior
            or prior.mode == "selected"
            or any(
                prior.frozen.get(field) != frozen[field]
                for field in ("project_type", "base_c_commit", "b_snapshot_ref", "backend")
            )
            or db.scalar(
                select(ledger.Run.run_id)
                .filter_by(task_id=prior.task_id, project_id=pid)
                .where(ledger.Run.phase != "merged")
                .limit(1)
            )
        ):
            raise conflict()
        changed = {
            k
            for k in current | prior.dependencies.keys()
            if _dependency_identity(docs.get(k, {}))
            != _dependency_identity(prior.dependencies.get(k, {}))
        }
        if not changed:
            return 0, [], False
        names = {t.casefold(): t for doc in docs.values() for t in doc["terms"]}
        if any(
            t.casefold() not in names for doc in prior.dependencies.values() for t in doc["terms"]
        ):
            raise conflict()
        eligible = {t.casefold(): t for t in _eligible_terms(docs.values())}
        return len(changed), sorted(eligible.values()), bool(names)
    if scope.baseline_task_id is not None:
        raise conflict()
    target = scope.target.strip().casefold() if scope.target else None
    terms = set(_eligible_terms((docs[k] for k in selected), target))
    if terms:
        return len(selected), sorted(terms), True
    raw = any(target is None or t.casefold() == target for k in selected for t in docs[k]["terms"])
    if target is not None and not raw:
        raise conflict()
    return len(selected), [], raw


def select_targets(db, pid, scope, docs, frozen):
    count, targets, _ = _select_targets(db, pid, scope, docs, frozen)
    return count, targets


def _preview_with_candidates(engine, settings, pid, user, scope):
    from .budget_ledger import _TASK

    factory = create_session_factory(engine)
    with factory.begin() as db:
        authorize(db, pid, user)
        release, backend = _latest(db, pid)
    frozen, view = frozen_sources._read(engine, settings, pid, user, release, backend)
    if not view.a_recall_enabled:
        raise conflict()
    docs = {
        k: dict(version=v["version_id"], sha=v["snapshot_sha256"], terms=[])
        for k, v in view.manifest["documents"].items()
    }
    canonical = {}
    for mention in view.manifest["mentions"]:
        term = mention["normalized_term"].strip()
        docs[mention["doc_id"]]["terms"].append(canonical.setdefault(term.casefold(), term))
    for doc in docs.values():
        doc["terms"] = sorted(set(doc["terms"]))
    with factory.begin() as db:
        selected = _selected_documents(db, pid, scope, docs)
    target = scope.target.strip().casefold() if scope.target else None
    triage_terms = sorted(
        {
            term
            for doc_id in selected
            for term in docs[doc_id]["terms"]
            if target is None or term.casefold() == target
        }
    )
    authorized_mentions = (
        enrich_authorized_occurrences(
            engine,
            settings,
            user_id=user,
            frozen=frozen,
            terms=triage_terms,
            pinned_view=view,
        )
        if triage_terms
        else []
    )
    decisions = _apply_target_triage(docs, authorized_mentions, triage_terms)
    with factory.begin() as db:
        from .synthesis_locks import prepare

        if scope.proposal_id:
            prepare(db, pid, {scope.proposal_id})
            authorize(db, pid, user)
        reauthorize(db, user_id=user, settings=settings, frozen=frozen)
        linked(db, pid, scope, frozen, user)
        count, targets, had_candidates = _select_targets(
            db, pid, scope, docs, frozen, expected_docs=selected
        )
        policy = read_policy_snapshot(db, settings, lock_read=True, stage2=True)
    signature = digest(
        [
            user,
            frozen,
            scope.model_dump(include=set(MigrationScope.model_fields)),
            sorted(selected),
            count,
            targets,
            TRIAGE_VERSION,
            [
                (target_key(target), decisions[target].as_dict())
                for target in sorted(decisions, key=target_key)
            ],
            [
                (
                    doc_id,
                    doc["version"],
                    doc["sha"],
                    sorted(
                        (entry["target_key"], tuple(entry["mention_ids"]))
                        for entry in doc.get("_d4_triage", [])
                    ),
                )
                for doc_id, doc in sorted(docs.items())
            ],
            policy.policy_digest,
        ]
    )
    data = MigrationPreview(
        batch_limit=settings.synthesis_map_batches_per_job,
        preview_digest=signature,
        release_id=release,
        backend=backend,
        target_documents=count,
        evidence_documents=len(docs),
        target_count=len(targets),
        targets=targets[:100],
        input_limit=_TASK.input_tokens,
        output_limit=_TASK.output_tokens,
    )
    return data, targets, docs, frozen, view, selected, policy.policy_digest, had_candidates


def preview(engine, settings, pid, user, scope):
    data, targets, docs, frozen, _, _, policy_digest, _ = _preview_with_candidates(
        engine, settings, pid, user, scope
    )
    return data, targets, docs, frozen, policy_digest


def _existing(db, pid, user, body):
    authorize(db, pid, user)
    task = db.execute(
        select(Task.task_id, Task.request_digest).filter_by(
            project_id=pid, user_id=user, key=body.idempotency_key
        )
    ).one_or_none()
    if task and task.request_digest != digest(body.model_dump()):
        raise conflict()
    return task


def start(engine, settings, pid, user, body):
    factory = create_session_factory(engine)
    with factory.begin() as db:
        existing = _existing(db, pid, user, body)
        if existing:
            return MigrationReceipt(task_id=existing.task_id)
    ledger.require_new_verification_policy(settings)
    info, targets, docs, frozen, view, selected, policy_digest, had_candidates = (
        _preview_with_candidates(engine, settings, pid, user, body)
    )
    if info.preview_digest != body.preview_digest:
        raise conflict()
    if not targets:
        if info.target_documents == 0 or not had_candidates:
            raise conflict()
        gathered = {}
    else:
        with pin_sources(engine, user, frozen, pinned_view=view):
            gathered = ledger.gather_many(
                engine, settings, user_id=user, frozen=frozen, targets=targets
            )
    with factory.begin() as db:
        from .synthesis_locks import prepare

        if body.proposal_id:
            prepare(db, pid, {body.proposal_id})
        if db.get_bind().dialect.name == "sqlite":
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        existing = _existing(db, pid, user, body)
        if existing:
            return MigrationReceipt(task_id=existing.task_id)
        reauthorize(db, user_id=user, settings=settings, frozen=frozen)
        proposal = linked(db, pid, body, frozen, user)
        if _select_targets(db, pid, body, docs, frozen, expected_docs=selected) != (
            info.target_documents,
            targets,
            had_candidates,
        ):
            raise conflict()
        policy = read_policy_snapshot(db, settings, lock_read=True, stage2=True)
        if policy.policy_digest != policy_digest:
            raise conflict()
        if policy.stage2_protocol == "semantic_v2" and policy.independent_verifier_count != 2:
            raise AppError.precondition_failed("MODEL_POLICY_INVALID", "需要两个独立核验模型")
        ledger.require_new_verification_policy(settings)
        task = Task(
            task_id=uuid4().hex,
            project_id=pid,
            user_id=user,
            key=body.idempotency_key,
            mode=body.mode,
            request_digest=digest(body.model_dump()),
            frozen=frozen,
            dependencies=docs,
        )
        db.add(task)
        pinned = ledger.pinned_policy_config(policy, settings)
        for target, items in gathered.items():
            run = ledger.attach_discovery(
                db,
                items,
                pinned=pinned,
                settings=settings,
                user_id=user,
                task_id=task.task_id,
                frozen=frozen,
                target=target,
                source=proposal.source if proposal else "migration",
            )
            if proposal:
                run.proposal_id = proposal.proposal_id
                run.revision = proposal.current_revision
            if run.blocker:
                set_run_blocker(run, kind="evidence", code="EVIDENCE_MISSING", message="无适用证据")
            else:
                _transition(db, run, user, "resume")
        return MigrationReceipt(task_id=task.task_id)


def register_reanalysis(db, run):
    # Slash separates internal keys from client-supplied idempotency keys.
    db.add(
        Task(
            task_id=run.task_id,
            project_id=run.project_id,
            user_id=run.user_id,
            key="reanalysis/" + run.run_id,
            mode="selected",
            request_digest=digest([run.previous_id, run.run_id]),
            frozen=run.frozen,
            dependencies={},
        )
    )


def exclude(engine, settings, pid, user, rid, key, body):
    from semantica_agent.modules.documents.parser import ParsedLine, scan_sensitive_content

    from .evidence_identity import evidence_fingerprint
    from .evidence_sources import iter_sources
    from .synthesis_records import Operation

    if scan_sensitive_content([ParsedLine(1, body.reason, "review")]):
        raise AppError.invalid("INVALID_EXCLUSION", "排除理由含敏感信息")
    factory = create_session_factory(engine)
    signature = digest([key, body.reason, body.expected_version])

    def check(db):
        from semantica_agent.modules.documents.snapshots import has_preloaded_evidence

        from .synthesis_locks import lock_run

        run = lock_run(db, rid, pid=pid, preflight=not has_preloaded_evidence(db, pid))
        if not run:
            raise ledger.invalid()
        reauthorize(db, user_id=user, settings=settings, frozen=run.frozen)
        from .synthesis_records import verify_run_origin

        verify_run_origin(db, run, user)
        old = db.scalar(
            select(Operation).filter_by(run_id=rid, user_id=user, key=body.idempotency_key)
        )
        if old:
            if old.action != "exclude" or old.result["signature"] != signature:
                raise conflict()
            return run, None, old.result["reference"]
        item = db.get(ledger.Evidence, (rid, key))
        if (
            run.phase != "blocked"
            or run.version != body.expected_version
            or not item
            or not item.required
            or item.status not in {"PENDING", "VERIFIED", "FAILED", "CONFLICTED"}
        ):
            raise ledger.invalid()
        return run, item, None

    with factory.begin() as db:
        run, item, replay = check(db)
        if replay:
            return replay
    sources = iter_sources(
        engine,
        settings,
        user_id=user,
        frozen=run.frozen,
        target=run.target,
        rank={(item.anchor["doc_id"], m["mention_id"]): 0 for m in item.mentions},
    )
    matched = [evidence_fingerprint(anchor, text) for _, anchor, text in sources]
    if not matched or matched != [key] * len(item.mentions):
        raise ledger.invalid()
    preloaded = None
    if engine.dialect.name == "sqlite":
        from semantica_agent.modules.documents.snapshots import capture_preloaded_evidence

        from .synthesis_records import preload_registered_call

        with factory() as pre_db:
            preload_registered_call(pre_db, run=run)
            preloaded = capture_preloaded_evidence(pre_db)
    with factory.begin() as db:
        if db.get_bind().dialect.name == "sqlite":
            from semantica_agent.modules.documents.snapshots import bind_preloaded_evidence

            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
            bind_preloaded_evidence(db, preloaded)
        run, item, replay = check(db)
        if replay:
            return replay
        run.version += 1
        run.updated_at = _utc_now()
        clear_run_blocker(run)
        if item.status == "CONFLICTED" and item.rules:
            # Keep the prior conflicting rule set in Decision. Re-read survivors
            # before resolving anything, including conflicts involving a third row.
            for other in db.scalars(
                select(ledger.Evidence).filter_by(run_id=rid, required=True, status="CONFLICTED")
            ):
                if other.fingerprint != key and other.rules:
                    other.status, other.rules, other.reason = "PENDING", [], "排除后待重新核实"
                    ledger._record(db, run, other, user)
        item.status, item.required, item.reason = "EXCLUDED", False, body.reason
        ledger._record(db, run, item, user)
        reference = dict(synthesis_run_id=rid, version=run.version)
        db.add(
            Operation(
                run_id=rid,
                user_id=user,
                key=body.idempotency_key,
                action="exclude",
                expected_version=body.expected_version,
                result=dict(signature=signature, reference=reference),
            )
        )
        return reference
