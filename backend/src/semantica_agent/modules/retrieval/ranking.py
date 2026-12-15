"""Stable per-channel rankings, reciprocal rank fusion and optional TEI reranking."""

import math
import re
from collections import Counter
from datetime import UTC, datetime

from sqlalchemy.orm import Session

from semantica_agent.core.errors import AppError
from semantica_agent.modules.builds.index_http import RemoteStores
from semantica_agent.modules.builds.indexes import open_indexes
from semantica_agent.modules.credentials.usecases import resolve_credential_secret
from semantica_agent.modules.operations.models import InfraService
from semantica_agent.modules.operations.usecases import (
    PURPOSE_PLATFORM_INFRA_SECRET,
    validate_infra_endpoint,
)
from semantica_agent.modules.projects.models import Project

from .catalog import catalog, supplements
from .schemas import DebugResults, SearchHit

_LIMIT = 64
_ORDER = {"C": 0, "A": 1, "B": 2}


def tokens(text):
    for word in re.findall(r"[a-z0-9_]+|[一-鿿]+", text.casefold()):
        if len(word) > 1 and word[0] >= "一":
            yield from (word[i : i + 2] for i in range(len(word) - 1))
        else:
            yield word


def bm25(query, units):
    terms = set(tokens(query))
    rows = {ref: Counter(tokens(f"{ref} {u.title} {u.text}")) for ref, u in units.items()}
    n = len(rows)
    lengths = {ref: sum(counts.values()) for ref, counts in rows.items()}
    avg = sum(lengths.values()) / max(n, 1) or 1
    df = Counter(t for counts in rows.values() for t in terms.intersection(counts))
    scores = {}
    for ref, counts in rows.items():
        norm = 1.2 * (0.25 + 0.75 * lengths[ref] / avg)
        score = sum(
            math.log(1 + (n - df[t] + 0.5) / (df[t] + 0.5)) * counts[t] * 2.2 / (counts[t] + norm)
            for t in sorted(terms.intersection(counts))
        )
        if score:
            scores[ref] = score
    return scores


def graph(q, units):
    scores = {}
    for ref, u in units.items():
        if u.zone != "C":
            continue
        if q in (ref.casefold(), u.title.casefold()):
            scores[ref] = 1.0
        elif q in (ref + " " + u.title + " " + " ".join(u.aliases)).casefold():
            scores[ref] = 0.8
    for ref in list(scores):
        for linked in units[ref].links:
            if linked in units:
                scores.setdefault(linked, 0.4)
    return scores


def vector_scores(engine, settings, release, units, query):
    view = release.manifest
    with Session(engine, expire_on_commit=False) as session:
        project = session.get(Project, release.project_id)
    indexes = open_indexes(settings, engine, project, view["index_config"])
    query_vector = indexes.stores.embed([query])[0]
    norm = math.hypot(*query_vector)
    if not norm or not math.isfinite(norm) or len(query_vector) != view["index_config"]["dim"]:
        raise ValueError("Malformed embedding")
    scores = {}
    for chunk in view["chunks"]:
        ref = chunk["id"] if chunk["zone"] == "A" else chunk["source"]
        if ref not in units:
            continue
        v = release.vectors[chunk["id"]]
        cosine = math.fsum(a * b for a, b in zip(v, query_vector, strict=True)) / (
            norm * math.hypot(*v)
        )
        if cosine > 0 and (view["index_config"]["backend"] != "local" or cosine > 0.999999):
            scores[ref] = max(scores.get(ref, 0), cosine)
    return scores


def rerank(engine, settings, pid, query, texts):
    with Session(engine, expire_on_commit=False) as session:
        service = session.get(InfraService, "rerank")
        project = session.get(Project, pid)
    if not service or not service.endpoint:
        raise ValueError("Reranker unavailable")
    validate_infra_endpoint("rerank", service.endpoint, settings)
    secret = resolve_credential_secret(
        engine,
        settings,
        owner_type="platform",
        owner_id="infra:rerank",
        purpose=PURPOSE_PLATFORM_INFRA_SECRET,
    ).secret
    with Session(engine) as session:
        current = session.get(InfraService, "rerank")
        if not current or current.version != service.version:
            raise ValueError("Configuration changed")
    client = RemoteStores(project, {}, {"rerank": service}, {"rerank": secret})
    data = client.rerank(query, texts)
    rows = sorted(data, key=lambda row: row["index"])
    if [row["index"] for row in rows] != list(range(len(texts))) or not all(
        math.isfinite(r["score"]) for r in rows
    ):
        raise ValueError("Incomplete reranking")
    return [r["score"] for r in rows]


def rank(engine, settings, release, request):
    units = catalog(release.manifest, set(request.zones))
    q = request.query.casefold()
    scores = {}
    ranks = {}
    for channel in dict.fromkeys(request.channels):
        if channel == "c_graph":
            results = graph(q, units)
        elif channel == "neo4j_bm25":
            results = bm25(q, units)
        elif channel == "dim_values":
            results = {
                ref: 1.0
                for ref, u in units.items()
                if (u.kind == "concept" and any(q in a.casefold() for a in u.aliases))
                or (u.eligible and u.kind == "binding" and q in u.aliases)
            }
        else:
            try:
                results = vector_scores(engine, settings, release, units, request.query)
            except (AppError, ValueError, TypeError, KeyError, OSError, IndexError) as exc:
                raise AppError(
                    status_code=503,
                    code="RETRIEVAL_UNAVAILABLE",
                    message="向量检索不可用，请稍后重试",
                ) from exc
        for i, ref in enumerate(sorted(results, key=lambda k: (-results[k], k))[:_LIMIT], 1):
            scores.setdefault(ref, {})[channel] = results[ref]
            ranks.setdefault(ref, {})[channel] = i
    more = supplements(release.manifest, units, set(scores), datetime.now(UTC).date(), q)
    hits = []
    for ref in sorted(set(scores) | more.keys()):
        u = units[ref]
        paths = [f"{ref} → {link}" for link in u.links if link in units]
        paths.extend(sorted(more.get(ref, ())))
        hits.append(
            SearchHit(
                ref=ref,
                zone=u.zone,
                kind=u.kind,
                title=u.title,
                source=u.source,
                snippet=u.text[:480],
                paths=paths,
                scores=scores.get(ref, {}),
                ranks=ranks.get(ref, {}),
                score=sum(1 / (60 + r) for r in ranks.get(ref, {}).values()),
                rerank_score=None,
                supplemental=ref in more,
                sql_eligible=u.eligible,
                reasons=list(u.reasons),
                evidence=None,
            )
        )

    def order(hit):
        return (_ORDER[hit.zone], -(hit.rerank_score or 0), -hit.score, hit.ref)

    hits.sort(key=order)
    degraded = []
    if hits and request.rerank_enabled and not request.evidence_ref:
        try:
            batch = hits[:_LIMIT]
            values = rerank(
                engine,
                settings,
                release.project_id,
                request.query,
                [h.title + " " + h.snippet for h in batch],
            )
            for h, value in zip(batch, values, strict=True):
                h.rerank_score = value
            hits[: len(batch)] = sorted(batch, key=order)
        except (AppError, ValueError, KeyError, OSError, TypeError):
            degraded.append("重排不可用，已保留初排")
    if request.evidence_ref:
        hit = next((h for h in hits if h.ref == request.evidence_ref), None)
        if not hit:
            raise AppError(
                status_code=404, code="EVIDENCE_UNAVAILABLE", message="出处不可用，请重新检索"
            )
        hit.evidence = units[hit.ref].text
        if hit.zone == "C" and hit.reasons:
            commit = release.manifest["c_commit"]
            hit.evidence += f"\n\nC 区提交 · {commit}\n资产 · {hit.ref}\n文件 · {hit.source}"
        hits = [hit]
    return DebugResults(
        release_id=release.release_id, hits=hits[: request.top_k], degraded=degraded
    )
