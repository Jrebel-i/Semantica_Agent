"""Exact, lexical and cosine candidates restricted to a single authorized release."""

import json
import math

from sqlalchemy import text
from sqlalchemy.orm import Session

from semantica_agent.modules.builds import indexes
from semantica_agent.modules.builds.lexicon import terms
from semantica_agent.modules.builds.pg_retention import pin_release
from semantica_agent.modules.builds.pg_store import verify_proofs
from semantica_agent.modules.projects.models import Project

CHANNEL_LIMIT = 25

_SEARCH = text("""
WITH visible AS NOT MATERIALIZED (
    SELECT CASE WHEN i.source->>'zone'='A' THEN i.item_id
                WHEN i.source->>'zone'='C' AND i.source->>'section_anchor' IS NOT NULL
                THEN c.source_ref || '#' || (i.source->>'section_anchor')
                ELSE c.source_ref END AS ref,
           c.name,c.aliases,c.lexical,c.source_ref,i.source->>'table_ref' AS table_ref,
           i.embedding_hash,i.project_id
      FROM semantica_search.knowledge_release_items i
      JOIN semantica_search.knowledge_search_cards c USING(project_id,card_hash)
     WHERE i.project_id=:pid AND i.release_id=:rid AND i.partition='chunk'
       AND i.source->>'zone'=ANY(:zones)
       AND NOT (c.source_ref=ANY(:blocked))
), scores AS (
    SELECT ref, 'exact' AS channel, 1.0 AS value
      FROM visible WHERE :exact AND
        (lower(ref)=:q OR lower(name)=:q OR lower(source_ref)=:q OR lower(table_ref)=:q OR
         EXISTS (SELECT FROM unnest(aliases) a WHERE lower(a)=:q))
    UNION ALL
    SELECT ref, 'lexical', ts_rank_cd(lexical,query)
      FROM visible, websearch_to_tsquery('simple',:query) query
     WHERE :lexical AND lexical @@ query
    UNION ALL
    SELECT v.ref,'vector',1-(e.embedding <=> CAST(:embedding AS public.vector))
      FROM visible v JOIN semantica_search.knowledge_embeddings e
        USING(project_id,embedding_hash)
     WHERE :vector AND e.dim=:dim AND e.model=:model AND e.model_version=:revision
       AND e.preprocessing_version=:preprocessing
    UNION ALL
    SELECT d.item_id,'dim_values',1.0 FROM semantica_search.knowledge_dim_values d
     WHERE :dimensions AND d.project_id=:pid AND d.release_id=:rid
       AND CASE WHEN d.item_id LIKE 'table:%' THEN :zone_b ELSE :zone_c END
       AND NOT (d.item_id=ANY(:blocked))
       AND (lower(d.label)=:q OR lower(d.code)=:q)
), ranked AS (
    SELECT ref,channel,max(value) AS score,
           row_number() OVER (PARTITION BY channel ORDER BY max(value) DESC,ref) AS position
      FROM scores GROUP BY channel,ref
)
SELECT ref,channel,score FROM ranked WHERE position<=:channel_limit ORDER BY channel,position
""")


def candidates(engine, settings, release, user_id, permission, query, zones, channels):
    manifest = release.manifest
    cfg = manifest["index_config"]
    vector = None
    if "vector" in channels:
        with Session(engine, expire_on_commit=False) as session:
            project = session.get(Project, release.project_id)
        embed = indexes.open_embedder(settings, engine, project, cfg)
        vector = indexes.query_embedding(embed, query, cfg["dim"], pgvector=True)
    output = {name: {} for name in channels}
    params = dict(
        member_count=release.member_count
        if release.member_count is not None
        else len(manifest["graph"]) + len(manifest["chunks"]),
        channel_limit=CHANNEL_LIMIT,
        pid=release.project_id,
        rid=release.release_id,
        q=query.casefold(),
        zones=zones,
        query=" OR ".join(
            '"' + term.replace('"', " ") + '"'
            for term in terms(query, manifest["dictionary"], cfg["tokenizer_version"])
        ),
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
