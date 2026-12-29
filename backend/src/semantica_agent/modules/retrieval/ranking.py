"""Stable per-channel rankings, reciprocal rank fusion and optional TEI reranking."""

import json
import math
import re
from collections import Counter
from datetime import UTC, datetime
from functools import lru_cache
from itertools import islice, zip_longest
from sys import float_info

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from semantica_agent.core.errors import AppError
from semantica_agent.modules.builds.index_http import ModelClient, indexed_values
from semantica_agent.modules.builds.indexes import open_indexes, query_embedding
from semantica_agent.modules.credentials.usecases import resolve_credential_secret
from semantica_agent.modules.operations.models import InfraService
from semantica_agent.modules.operations.usecases import (
    PURPOSE_PLATFORM_INFRA_SECRET,
    validate_infra_endpoint,
)
from semantica_agent.modules.projects.models import Project

from .catalog import catalog, supplements
from .postgres import (
    CHANNEL_LIMIT,
    METADATA_INTENT,
    candidates,
    contains_term,
    dimension_terms,
    exact_terms,
    identifiers,
)
from .schemas import DebugResults, SearchHit

_ORDER = {"C": 0, "A": 1, "B": 2}
_RRF_K = 60


_LOCAL_TOKEN = re.compile(r"(?<![a-z0-9_.+-])[+-]?[a-z0-9_]+(?:[.+-][a-z0-9_]+)*|[一-鿿]+")


def tokens(text):
    for word in _LOCAL_TOKEN.findall(text.casefold()):
        if len(word) > 1 and word[0] >= "一":
            yield from (word[i : i + 2] for i in range(len(word) - 1))
        elif "." in word and word[0] not in "+-" and "-" not in word and "+" not in word:
            yield from (part for part in word.split(".") if part)
        else:
            yield word


def _snippet(unit, query, terms):
    """Show the matched table fields without changing the pinned source text."""
    if unit.zone != "B" or unit.kind != "table":
        return unit.text[:480]
    table = json.loads(unit.text)
    fields = []
    for col in table.get("columns") or []:
        if not isinstance(col, dict):
            continue
        name = str(col.get("name") or "")
        comment = str(col.get("comment") or "")
        text = f"{name} {comment}".strip()
        overlap = len(terms.intersection(tokens(text)))
        if overlap or query in text.casefold():
            priority = (query == name.casefold(), query in text.casefold(), overlap)
            fields.append((priority, text))
    if not fields:
        return unit.text[:480]
    fields.sort(key=lambda pair: pair[0], reverse=True)
    description = str(table.get("table_comment") or "")[:100]
    return " · ".join(filter(None, [description, *(text for _, text in fields[:8])]))[:480]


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


def exact(terms, units):
    matches = {
        ref: 1.0
        for ref, u in units.items()
        if terms
        & {
            ref.casefold(),
            u.title.casefold(),
            ref.removeprefix("table:").casefold(),
            *(a.casefold() for a in u.aliases),
        }
    }
    for ref, unit in units.items():
        if unit.zone != "B" or not terms:
            continue
        table = ref.removeprefix("table:").casefold()
        if table in terms:
            matches[ref] = 4.0
        elif table.rsplit(".", 1)[-1] in terms:
            matches[ref] = 3.0
        elif any(
            str(c.get("name") or "").casefold() in terms
            for c in json.loads(unit.text).get("columns", ())
        ):
            matches[ref] = 2.0
    return matches


@lru_cache(maxsize=16)
def _dependencies(project_id, release_id, nodes):
    """Only cache authorized dependency keys, never evidence or execution eligibility."""
    return {
        ref: (
            (ref.casefold(), title.casefold()),
            tuple(label.casefold() for label in (ref, title, *aliases)),
            links,
        )
        for ref, title, aliases, links in nodes
    }


def graph(q, units, release):
    nodes = tuple((ref, u.title, u.aliases, u.links) for ref, u in units.items() if u.zone == "C")
    edges = _dependencies(release.project_id, release.release_id, nodes)
    scores = {}
    for ref, (keys, labels, _) in edges.items():
        if q in keys:
            scores[ref] = 1.0
        elif any(contains_term(q, label) for label in labels):
            scores[ref] = 0.8
    for ref in list(scores):
        for linked in edges[ref][2]:
            if linked in units:
                scores.setdefault(linked, 0.4)
    return scores


def vector_scores(engine, settings, release, units, query):
    view = release.manifest
    with Session(engine, expire_on_commit=False) as session:
        project = session.get(Project, release.project_id)
    indexes = open_indexes(settings, engine, project, view["index_config"])
    query_vector = query_embedding(indexes.stores.embed, query, view["index_config"]["dim"])
    norm = math.hypot(*query_vector)
    scores = {}
    for chunk in view["chunks"]:
        ref = chunk["id"] if chunk["zone"] == "A" else chunk["source"]
        if chunk["zone"] == "C" and "section_anchor" in chunk:
            ref += "#" + chunk["section_anchor"]
        if ref not in units:
            continue
        v = release.vectors[chunk["id"]]
        cosine = math.fsum(a * b for a, b in zip(v, query_vector, strict=True)) / (
            norm * math.hypot(*v)
        )
        if cosine > 0.999999:
            scores[ref] = max(scores.get(ref, 0), cosine)
    return scores


def rerank(engine, settings, pid, query, texts):
    with Session(engine, expire_on_commit=False) as session:
        service = session.get(InfraService, "rerank")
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
    client = ModelClient({}, {"rerank": service}, {"rerank": secret})
    data = client.rerank(query, texts)
    scores = indexed_values(data, len(texts), "score", "Incomplete reranking")
    if not all(type(score) in (int, float) and abs(score) <= float_info.max for score in scores):
        raise ValueError("Incomplete reranking")
    return scores


def search(
    engine, settings, pid, user_id, request, *, permission="retrieval:debug", include_release=False
):
    from semantica_agent.modules.builds.views import read_for_search

    try:
        release = read_for_search(
            engine,
            settings,
            pid,
            user_id,
            request.release_id,
            permission=permission,
        )
        results = rank(engine, settings, release, request, user_id=user_id, permission=permission)
        return (results, release) if include_release else results
    except (SQLAlchemyError, ValueError, TypeError, KeyError, OSError, IndexError) as exc:
        raise AppError.unavailable(
            "RETRIEVAL_UNAVAILABLE", "发布检索来源不可用，请稍后重试"
        ) from exc


def _ranked_buckets(scores, units):
    buckets = {zone: [] for zone in _ORDER}
    for ref in scores:
        buckets[units[ref].zone].append(ref)
    for bucket in buckets.values():
        bucket.sort(key=lambda ref: (-scores[ref], ref))
    return buckets.values()


def _round_robin(buckets):
    for row in zip_longest(*buckets):
        yield from (item for item in row if item is not None)


def _discovery_order(refs, units, priorities):
    """Pin named tables across reranking. Reserve three of five slots for discovery."""
    tables, other = [], []
    for ref in refs:
        (tables if units[ref].zone == "B" else other).append(ref)
    tables.sort(key=lambda ref: -priorities.get(ref, 0))
    named = sum(priorities.get(ref, 0) >= 3 for ref in tables)
    yield from tables[:named]
    remaining = iter(tables[named:])
    others = iter(other)
    for row in zip_longest(remaining, remaining, others, remaining, others):
        yield from (ref for ref in row if ref is not None)


def _reranked(batch, values):
    # Work on copies so a malformed response can never partially update the page.
    buckets = {zone: [] for zone in _ORDER}
    for hit, value in zip(batch, values, strict=True):
        buckets[hit.zone].append(hit.model_copy(update={"rerank_score": value}))
    for bucket in buckets.values():
        bucket.sort(key=lambda h: (-h.rerank_score, h.ref))
    # A table snippet covers only part of its schema. Fuse dense rerank positions
    # with the full-index signals, then put each zone back in its original slots.
    tables = buckets["B"]
    position, last = 0, None
    for hit in tables:
        if hit.rerank_score != last:
            position += 1
            last = hit.rerank_score
        hit.score += 1 / (_RRF_K + position)
    tables.sort(key=lambda h: (-h.score, h.ref))
    result = list(_round_robin(buckets.values()))
    # Promote the winning zone head within round one. Every larger prefix still
    # includes that head, and subsequent rounds keep the fixed C/A/B quotas.
    count = sum(bool(bucket) for bucket in buckets.values())
    winner = max(range(count), key=lambda i: result[i].rerank_score)
    result.insert(0, result.pop(winner))
    return result


def _restored_units(view, units, zones):
    """Only legacy graph definitions can lack sealed chunks until the next build."""
    if "C" not in zones or view.get("build_contract_version") != "s17.5":
        return {}
    indexed = {c["source"] for c in view["chunks"] if c["zone"] == "C"}
    return {
        ref: unit
        for ref, unit in units.items()
        if unit.zone == "C" and ref in view["evidence"] and ref not in indexed
    }


def rank(engine, settings, release, request, *, user_id=None, permission="retrieval:debug"):
    zones = set(request.zones)
    a_recall_enabled = release.a_recall_enabled and release.manifest.get("a_policy", {}).get(
        "online_recall", True
    )
    if not a_recall_enabled:
        zones.discard("A")
    q = request.query.casefold()
    scores = {}
    ranks = {}
    is_pg = release.vectors is None
    selected = dict.fromkeys(request.channels)
    channels = None
    if is_pg:
        channels = candidates(
            engine, settings, release, user_id, permission, request.query, sorted(zones), selected
        )
    units = catalog(release.manifest, zones, candidates=channels)
    by_channel = {}
    local = _restored_units(release.manifest, units, zones) if is_pg else units
    local_terms = set()
    if local and ("exact" in selected or "dim_values" in selected):
        local_terms = exact_terms(q, release.manifest.get("dictionary", ()))
    for kind in selected:
        if kind == "c_graph":
            by_channel[kind] = graph(q, units, release)
            continue
        results = {}
        if is_pg:
            results = {ref: score for ref, score in channels[kind].items() if ref in units}
            if not local or kind == "vector":
                by_channel[kind] = results
                continue
        if kind == "exact":
            results.update(exact(local_terms, local))
        elif kind == "lexical":
            results.update(bm25(q, local))
        elif kind == "dim_values":
            dimensions = dimension_terms(q, local_terms)
            results.update(
                (ref, 1.0)
                for ref, u in local.items()
                if (u.kind == "concept" or (u.eligible and u.kind == "binding"))
                and any(a.casefold() in dimensions for a in u.aliases)
            )
        else:
            try:
                results = vector_scores(engine, settings, release, units, request.query)
            except (AppError, ValueError, TypeError, KeyError, OSError, IndexError) as exc:
                raise AppError.unavailable(
                    "RETRIEVAL_UNAVAILABLE", "向量检索不可用，请稍后重试"
                ) from exc
        by_channel[kind] = results
    for channel, results in by_channel.items():
        for bucket in _ranked_buckets(results, units):
            for i, ref in enumerate(bucket[:CHANNEL_LIMIT], 1):
                scores.setdefault(ref, {})[channel] = results[ref]
                ranks.setdefault(ref, {})[channel] = i
    more = {}
    if "A" in zones and scores:
        more = supplements(release.manifest, units, set(scores), datetime.now(UTC).date(), q)
    fused = {
        ref: sum((1.5 if k == "exact" else 1) / (_RRF_K + r) for k, r in ranks.get(ref, {}).items())
        for ref in scores.keys() | more.keys()
    }
    names = identifiers(q)
    priorities = {}
    if names:
        for ref, values in scores.items():
            if units[ref].zone != "B":
                continue
            table = ref.removeprefix("table:").casefold()
            if table in names:
                priorities[ref] = 4
            elif table.rsplit(".", 1)[-1] in names:
                priorities[ref] = 3
            elif values.get("exact") == 2:
                priorities[ref] = 2
    discovery = bool(METADATA_INTENT.search(q) or priorities)
    if request.evidence_ref:
        if request.evidence_ref not in fused:
            raise AppError.not_found("EVIDENCE_UNAVAILABLE", "出处不可用，请重新检索")
        selected_refs = [request.evidence_ref]
    else:
        # Reranking only permutes the first batch. Later rows cannot affect this page.
        limit = max(request.top_k, CHANNEL_LIMIT if request.rerank_enabled else 0)
        ordered = _round_robin(_ranked_buckets(fused, units))
        if discovery:
            ordered = _discovery_order(ordered, units, priorities)
        selected_refs = list(islice(ordered, limit))
    hits = []
    terms = set(tokens(q))
    for ref in selected_refs:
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
                source_path="c_zone/" + u.source if u.zone == "C" else None,
                anchor=(u.anchor or ref) if u.zone == "C" else None,
                start_line=u.start_line,
                end_line=u.end_line,
                snippet=_snippet(u, q, terms),
                paths=paths,
                scores=scores.get(ref, {}),
                ranks=ranks.get(ref, {}),
                score=fused[ref],
                rerank_score=None,
                supplemental=ref in more,
                sql_eligible=u.eligible,
                reasons=[],
                evidence=u.text if request.evidence_ref else None,
            )
        )

    degraded = []
    if hits and request.rerank_enabled and not request.evidence_ref:
        try:
            batch = hits[:CHANNEL_LIMIT]
            values = rerank(
                engine,
                settings,
                release.project_id,
                request.query,
                [h.title + " " + h.snippet for h in batch],
            )
            hits[: len(batch)] = _reranked(batch, values)
        except (AppError, ValueError, KeyError, OSError, TypeError):
            degraded.append("重排不可用，已保留初排")
    if discovery:
        by_ref = {hit.ref: hit for hit in hits}
        hits = [by_ref[ref] for ref in _discovery_order(by_ref, units, priorities)]
    else:
        hits = sorted(hits[: request.top_k], key=lambda h: _ORDER[h.zone])
    return DebugResults(
        a_recall_enabled=a_recall_enabled,
        storage_backend=release.storage_backend,
        channels=list(by_channel),
        release_id=release.release_id,
        hits=hits[: request.top_k],
        degraded=degraded,
    )
