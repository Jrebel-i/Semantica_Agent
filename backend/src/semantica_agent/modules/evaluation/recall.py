"""Approved ticket projections are supplementary examples, never evidence grants."""

from dataclasses import dataclass
from functools import cached_property

from sqlalchemy import func, or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from semantica_agent.core.errors import AppError
from semantica_agent.modules.builds.views import _exclude_withdrawn
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.usecases import resolve_job_actor
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.projects.pg_scope import search_transaction
from semantica_agent.modules.retrieval.ranking import tokens

from .models import Recall, bind_recall
from .sanitize import variant_key


@dataclass(frozen=True)
class EvaluationExclusions:
    source_ids: frozenset[str]
    variants: frozenset[str]

    @cached_property
    def variant_keys(self):
        return frozenset(variant_key(q) for q in self.variants)

    def excludes(self, ticket_id, question):
        return ticket_id in self.source_ids or variant_key(question) in self.variant_keys


def _allowed(db, release, warehouse):
    # search() already filters withdrawn sections. A TICKETS-only read uses
    # read_release(), which also supports historical evidence and needs this fence.
    view = dict(release.manifest)
    refs = set()
    sql_refs = set()
    tables = set()
    if release.a_recall_enabled and view["documents"]:
        _exclude_withdrawn(db, release.project_id, view)
        refs.update(c["doc_id"] for c in view["chunks"] if c["zone"] == "A")
    for node in view["graph"]:
        key = node["id"]
        if key in view["quarantine"]:
            continue
        if node["zone"] == "C":
            refs.add(key)
            if node["kind"] == "knowledge":
                refs.update(key + "#" + s["section_anchor"] for s in node["payload"]["sections"])
            if node.get("sql_eligible"):
                sql_refs.add(key)
        elif warehouse and node["zone"] == "B" and node["kind"] == "table":
            tables.add(node["payload"]["table_fqn"])
    return refs | tables, sql_refs, tables


def _examples(db, release, query, top_k, evaluation):
    pid = release.project_id
    project = db.get(Project, pid)
    if (
        not project
        or project.status != "active"
        or project.project_type != release.manifest["policy"]["project_type"]
    ):
        raise AppError.conflict("PROJECT_NOT_READY", "项目不可用")
    bind_recall(db, pid, release.release_id, release.storage_backend)
    scope = (
        Recall.project_id == pid,
        Recall.release_id == release.release_id,
        Recall.backend == release.storage_backend,
    )
    # Use S08 literal tokens and a bounded preselection. Load SQL only for
    # approved winners, after checking evaluation exclusions and live references.
    words = list(dict.fromkeys(tokens(query)))[:16]
    question = func.lower(Recall.question)
    matches = [question.contains(t, autoescape=True) for t in words]
    candidates = select(Recall.ticket_id, Recall.question, Recall.references).where(
        *scope, or_(question == query.lower(), *matches)
    )
    if evaluation:
        candidates = candidates.where(
            Recall.ticket_id.not_in(evaluation.source_ids),
            Recall.variant_key.not_in(evaluation.variant_keys),
        )
    else:
        candidates = candidates.order_by((question == query.lower()).desc())
    rows = db.execute(
        candidates.order_by(Recall.created_at.desc(), Recall.ticket_id).limit(100)
    ).all()
    if not rows:
        return []
    warehouse = project.project_type == "warehouse"
    visible, sql_refs, tables = _allowed(db, release, warehouse)
    ranked = []
    word_set = set(words)
    folded_query = query.casefold()
    for row in rows:
        if evaluation and evaluation.excludes(row.ticket_id, row.question):
            continue
        if not row.references or not set(row.references) <= visible:
            continue
        overlap = len(word_set.intersection(tokens(row.question)))
        exact = row.question.casefold() == folded_query
        if overlap or exact:
            ranked.append((not exact, -overlap, row.ticket_id))
    ids = [ticket for _, _, ticket in sorted(ranked)[:top_k]]
    if not ids:
        return []
    # A withdrawal committed during ranking must also remove its answer.
    lookup = {
        row.ticket_id: row
        for row in db.scalars(select(Recall).where(*scope, Recall.ticket_id.in_(ids)))
    }
    result = []
    for key in ids:
        row = lookup.get(key)
        if not row:
            continue
        item = dict(ticket_id=key, question=row.question)
        refs = set(row.references)
        if (
            warehouse
            and row.verified_sql
            and row.verified_dialect in ("Doris", "Presto")
            and refs & tables
            and refs & sql_refs
        ):
            item.update(verified_sql=row.verified_sql, verified_dialect=row.verified_dialect)
        result.append(item)
    return result


def similar_tickets(engine, context, release, query, top_k):
    evaluation = getattr(context, "evaluation", None)
    if evaluation is not None or getattr(context, "is_evaluation", False):
        if not isinstance(evaluation, EvaluationExclusions) or not evaluation.variants:
            return []
    if not 1 <= top_k <= 20:
        raise ValueError("Invalid ticket limit")
    try:
        if release.storage_backend != "postgresql":
            raise ValueError("Unrecognized ticket backend")
        if engine.dialect.name != "sqlite":
            with search_transaction(
                engine,
                user_id=context.user_id,
                project_id=release.project_id,
                release_id=release.release_id,
                permission="ask:chat",
            ) as db:
                return _examples(db, release, query, top_k, evaluation)
        with Session(engine) as db, db.begin():
            actor = resolve_job_actor(
                db, user_id=context.user_id, job_id="ticket_recall", project_id=release.project_id
            )
            require_permission(actor, "ask:chat", project_id=release.project_id)
            return _examples(db, release, query, top_k, evaluation)
    except SQLAlchemyError as exc:
        raise AppError.unavailable("TICKET_RECALL_UNAVAILABLE", "历史工单来源不可用") from exc
