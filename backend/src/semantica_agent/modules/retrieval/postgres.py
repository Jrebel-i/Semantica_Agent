"""Exact, lexical and cosine candidates restricted to a single authorized release."""

import json
import math
import os
import re

from sqlalchemy import text
from sqlalchemy.orm import Session

from semantica_agent.modules.builds import indexes
from semantica_agent.modules.builds.lexicon import terms
from semantica_agent.modules.builds.pg_retention import pin_release
from semantica_agent.modules.builds.pg_store import verify_proofs
from semantica_agent.modules.projects.models import Project

CHANNEL_LIMIT = 25

_IDENTIFIER = re.compile(r"(?<![a-z0-9_.+-])[+-]?[a-z0-9_]+(?:[.+-][a-z0-9_]+)*")


METADATA_INTENT = re.compile(
    r"字段|表结构|血缘|上游|下游|哪(?:个|张|些)(?:物理|数据|业务|明细|分区)?表|什么表|找表|查表"
    r"|表名|注释|列名|元数据|分区(?:列|键|信息|方式)|数据来源|来自哪|有哪些列|表清单|表列表|表描述"
)


def identifiers(query):
    return set(_IDENTIFIER.findall(query.casefold()))


def contains_term(query, term):
    """Chinese may adjoin identifiers, but GMV2, net_GMV, -1, +1 and ORD-1 are indivisible."""
    if not term or term not in query:
        return False
    ascii_left = term[0].isascii() and (term[0].isalnum() or term[0] in "_+-")
    ascii_right = term[-1].isascii() and (term[-1].isalnum() or term[-1] in "_+-")
    left = r"(?<![a-z0-9_+-])(?<![a-z0-9_]\.)" if ascii_left else ""
    right = r"(?![a-z0-9_+-]|\.[a-z0-9_])" if ascii_right else ""
    return not (left or right) or bool(re.search(left + re.escape(term) + right, query))


def exact_terms(query, dictionary):
    result = {query, *_IDENTIFIER.findall(query)}
    for word in dictionary:
        term = word.casefold()
        if contains_term(query, term):
            result.add(term)
    return result


def dimension_terms(query, exact):
    # Reserve space for complete identifiers and dictionary matches before adding
    # short Chinese phrases for unpublished vocabulary such as airline names.
    result = {query}
    for term in sorted(exact, key=lambda t: (-len(t), t)):
        if len(result) >= 256:
            return result
        result.add(term)
    for word in re.findall(r"[一-鿿]+", query):
        for width in range(2, min(len(word), 8) + 1):
            for start in range(len(word) - width + 1):
                if len(result) >= 256:
                    return result
                result.add(word[start : start + width])
    return result


_SEARCH = text("""
WITH visible AS NOT MATERIALIZED (
    SELECT CASE WHEN i.source->>'zone'='A' THEN i.item_id
                WHEN i.source->>'zone'='C' AND i.source->>'section_anchor' IS NOT NULL
                THEN c.source_ref || '#' || (i.source->>'section_anchor')
                ELSE c.source_ref END AS ref,
           i.source->>'zone' AS zone,
           c.name,c.aliases,c.lexical,c.source_ref,i.source->>'table_ref' AS table_ref,
           i.source->'column_names' AS column_names, i.embedding_hash,i.project_id
      FROM semantica_search.knowledge_release_items i
      JOIN semantica_search.knowledge_search_cards c USING(project_id,card_hash)
     WHERE i.project_id=:pid AND i.release_id=:rid AND i.partition='chunk'
       AND i.source->>'zone'=ANY(:zones)
       AND NOT (c.source_ref=ANY(:blocked))
), scores AS (
    SELECT ref, zone, 'exact' AS channel,
           CASE WHEN lower(table_ref)=ANY(:exact_terms) THEN 4.0
                WHEN lower(split_part(table_ref,'.',3))=ANY(:exact_terms) THEN 3.0
                WHEN jsonb_exists_any(column_names, CAST(:exact_terms AS text[])) THEN 2.0
                ELSE 1.0 END AS value
      FROM visible WHERE :exact AND
        (lower(ref)=ANY(:exact_terms) OR lower(name)=ANY(:exact_terms)
         OR lower(source_ref)=ANY(:exact_terms) OR lower(table_ref)=ANY(:exact_terms)
         OR lower(split_part(table_ref,'.',3))=ANY(:exact_terms)
         OR jsonb_exists_any(column_names, CAST(:exact_terms AS text[]))
         OR EXISTS (SELECT FROM unnest(aliases) a WHERE lower(a)=ANY(:exact_terms)))
    UNION ALL
    SELECT ref, zone, 'lexical', ts_rank_cd(lexical,query)
      FROM visible, websearch_to_tsquery('simple',:lexical_terms) query
     WHERE :lexical AND lexical @@ query
    UNION ALL
    SELECT v.ref,v.zone,'vector',1-(e.embedding <=> CAST(:embedding AS public.vector))
      FROM visible v JOIN semantica_search.knowledge_embeddings e
        USING(project_id,embedding_hash)
     WHERE :vector AND e.dim=:dim AND e.model=:model AND e.model_version=:revision
       AND e.preprocessing_version=:preprocessing
    UNION ALL
    SELECT d.item_id,CASE WHEN d.item_id LIKE 'table:%' THEN 'B' ELSE 'C' END,
           'dim_values',1.0 FROM semantica_search.knowledge_dim_values d
     WHERE :dimensions AND d.project_id=:pid AND d.release_id=:rid
       AND CASE WHEN d.item_id LIKE 'table:%' THEN :zone_b ELSE :zone_c END
       AND NOT (d.item_id=ANY(:blocked))
       AND (lower(d.label)=ANY(:dimension_terms) OR lower(d.code)=ANY(:dimension_terms))
), ranked AS (
    SELECT ref,zone,channel,max(value) AS score,
           row_number() OVER (PARTITION BY channel, zone ORDER BY max(value) DESC,ref) AS position
     FROM scores GROUP BY channel,zone,ref
    HAVING channel <> 'vector' OR max(value) >= :min_similarity
)
SELECT ref,channel,score FROM ranked WHERE position<=:channel_limit ORDER BY channel,zone,position
""")


def candidates(engine, settings, release, user_id, permission, query, zones, channels):
    manifest = release.manifest
    cfg = manifest["index_config"]
    vector = None
    min_similarity = -1.0
    if "vector" in channels:
        min_similarity = float(os.getenv("SEMANTICA_VECTOR_MIN_SIMILARITY", "-1"))
        if not -1 <= min_similarity <= 1:
            raise ValueError("Invalid minimum cosine similarity")
        with Session(engine, expire_on_commit=False) as session:
            project = session.get(Project, release.project_id)
        embed = indexes.open_embedder(settings, engine, project, cfg)
        vector = indexes.query_embedding(embed, query, cfg["dim"], pgvector=True)
    output = {name: {} for name in channels}
    q = query.casefold()
    exact = (
        exact_terms(q, manifest["dictionary"])
        if "exact" in channels or "dim_values" in channels
        else set()
    )
    if not release.a_recall_enabled or not manifest.get("a_policy", {}).get("online_recall", True):
        zones = [zone for zone in zones if zone != "A"]
    params = dict(
        member_count=release.member_count
        if release.member_count is not None
        else len(manifest["graph"]) + len(manifest["chunks"]),
        channel_limit=CHANNEL_LIMIT,
        pid=release.project_id,
        rid=release.release_id,
        exact_terms=sorted(exact),
        dimension_terms=sorted(dimension_terms(q, exact)) if "dim_values" in channels else [],
        min_similarity=min_similarity,
        zones=zones,
        lexical_terms=" OR ".join(
            '"' + term.replace('"', " ") + '"'
            for term in terms(
                query,
                [word for word in manifest["dictionary"] if contains_term(q, word.casefold())],
                cfg["tokenizer_version"],
            )
        )
        if "lexical" in channels
        else "",
        # The projected quarantine includes live revocations as well as retained exclusions.
        blocked=[*manifest["quarantine"], *release.withdrawn_sections],
        lexical="lexical" in channels,
        exact="exact" in channels,
        vector=vector is not None,
        dimensions="dim_values" in channels,
        zone_c="C" in zones,
        zone_b="B" in zones,
        embedding=json.dumps(vector, allow_nan=False) if vector else None,
        model=cfg["model"],
        revision=cfg["model_version"],
        dim=cfg["dim"],
        preprocessing=cfg["preprocessing_version"],
    )
    with Session(engine) as session, session.begin():
        pin_release(session, user_id, release.project_id, release.release_id, permission=permission)
        if not session.scalar(
            text("""
            SELECT 1 FROM semantica_search.knowledge_candidates
             WHERE project_id=:pid AND release_id=:rid AND sealed AND manifest_sha256=:digest
               AND :member_count=(SELECT count(*) FROM semantica_search.knowledge_release_items
                       WHERE project_id=:pid AND release_id=:rid)
               AND (NOT :lexical OR EXISTS (
                    SELECT FROM pg_catalog.pg_index i
                      JOIN pg_catalog.pg_class c ON c.oid=i.indexrelid
                      JOIN pg_catalog.pg_am am ON am.oid=c.relam
                      JOIN pg_catalog.pg_attribute a ON a.attrelid=i.indrelid
                       AND a.attnum=i.indkey[0]
                     WHERE i.indexrelid=to_regclass('semantica_search.ix_pg_lexical')
                       AND i.indrelid='semantica_search.knowledge_search_cards'::regclass
                       AND i.indisvalid AND i.indisready AND i.indislive AND i.indpred IS NULL
                       AND i.indnkeyatts=1 AND a.attname='lexical' AND am.amname='gin'
               ))
        """),
            {**params, "digest": release.manifest_digest},
        ):
            raise ValueError("Unverified release")
        # Only legacy publications with proof rows need this additional integrity check.
        if manifest.get("join_proofs"):
            verify_proofs(
                session,
                dict(pid=release.project_id, rid=release.release_id),
                manifest,
                visible_only=True,
            )
        for ref, channel, score in session.execute(_SEARCH, params):
            if not math.isfinite(value := float(score)):
                raise ValueError("Invalid retrieval score")
            output[channel][ref] = value
    return output
