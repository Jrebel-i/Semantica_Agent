"""Write immutable PG candidates outside pointer transactions. All reads use a fixed scope."""

import hashlib
import json
import struct
from collections.abc import Callable
from dataclasses import dataclass, field
from itertools import batched

from sqlalchemy import Engine, text
from sqlalchemy.orm import Session

from semantica_agent.core.errors import AppError
from semantica_agent.modules.jobs.usecases import ClaimedJob
from semantica_agent.modules.projects.pg_scope import SearchPermission, authorize_scope

from .dimensions import binding_literal
from .indexes import MissingIndex, _check_version
from .lexicon import compile_terms
from .policy import baseline, digest


def _json(data) -> str:
    return json.dumps(
        data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def _hash(data) -> str:
    return digest(_json(data))


def _authorize(session, project_id, user_id, version, *, building=True, permission="builds:manage"):
    _check_version(version)
    authorize_scope(
        session,
        user_id=user_id,
        project_id=project_id,
        release_id=version,
        permission=permission,
        building=building,
    )


def _attempt(session, job, version, inputs, *, publishing=False):
    _authorize(session, job.project_id, job.user_id, version)
    if inputs["project_id"] != job.project_id or _hash(inputs) != job.input_version:
        raise ValueError("Candidate manifest mismatch")
    row = session.execute(
        text("""
        SELECT j.state,j.lease_token,j.lease_until>clock_timestamp() AS live,
               b.release_id,b.stage,b.published_digest,
               encode(sha256(convert_to(b.manifest,'UTF8')),'hex') AS manifest_digest
          FROM public.background_jobs j JOIN public.knowledge_builds b
            ON (j.project_id,j.job_id)=(b.project_id,b.job_id)
         WHERE j.project_id=:pid AND j.job_id=:jid AND j.attempt=:attempt
           AND b.storage_backend=:target AND j.kind='s07_build'
           AND j.input_version=:fingerprint AND j.user_id=:uid
    """),
        dict(
            pid=job.project_id,
            jid=job.job_id,
            attempt=job.attempt,
            fingerprint=job.input_version,
            target="postgresql",
            uid=job.user_id,
        ),
    ).one_or_none()
    if not row or row.manifest_digest != job.input_version:
        raise ValueError("Candidate not owned by this build")
    if publishing:
        if (row.state, row.stage, row.release_id, row.published_digest) != (
            "succeeded",
            "published",
            version,
            job.input_version,
        ):
            raise ValueError("Expected fenced release in this transaction")
    elif (
        row.state != "running"
        or row.lease_token != job.lease_token
        or not row.live
        or row.release_id
    ):
        raise AppError.conflict("BUILD_LEASE_LOST", "构建租约已失效")


@dataclass
class _Projection:
    members: dict = field(default_factory=dict)
    cards: dict = field(default_factory=dict)
    embeddings: dict = field(default_factory=dict)
    dimensions: set = field(default_factory=set)


def _project(inputs: dict) -> _Projection:
    cfg = inputs["index_config"]
    if (
        cfg["backend"] != "postgresql"
        or type(cfg["dim"]) is not int
        or not 1 <= cfg["dim"] <= 16000
        or not all(
            str(cfg[k] or "").strip()
            for k in (
                "model",
                "model_version",
                "preprocessing_version",
                "card_version",
                "tokenizer_version",
            )
        )
    ):
        raise ValueError("Invalid PostgreSQL embedding configuration")
    model = dict(
        model=cfg["model"],
        model_version=str(cfg["model_version"]),
        dim=cfg["dim"],
        preprocessing_version=str(cfg["preprocessing_version"]),
    )
    result = _Projection()
    joins = {node["id"]: node for node in inputs["graph"] if node["kind"] == "join"}
    proofs = inputs.get("join_proofs")
    if proofs is None:
        proofs = {}
    if not isinstance(proofs, dict) or any(
        key not in joins
        or not joins[key]["sql_eligible"]
        or not isinstance(proof, dict)
        or not isinstance(proof.get("scope"), dict)
        or proof["scope"].get("project_id") != inputs["project_id"]
        or proof["scope"].get("ref") != key
        or not isinstance(proof.get("report_sha256"), str)
        or not proof["report_sha256"].strip()
        or proof["report_sha256"] != joins[key]["payload"].get("quality_report_sha256")
        for key, proof in proofs.items()
    ):
        raise ValueError("Missing or mismatched join proof")
    from .public_assets import aliases as asset_aliases

    names = {}
    nodes = {node["id"]: node for node in inputs["graph"]}
    for node in inputs["graph"]:
        ref = node["id"]
        if ref in names:
            raise ValueError("Duplicate graph identifier")
        name = node.get("name") or node.get("title") or ref
        aliases = sorted(set(asset_aliases(node, nodes))) if node.get("payload") else []
        names[ref] = (node["kind"], name, aliases)
        result.members["graph", ref] = (node, None, None)
        if node["kind"] == "concept":
            for alias in aliases:
                result.dimensions.add((ref, "synonym", ref, alias))
        elif node["kind"] == "table" and inputs["policy"]["project_type"] == "warehouse":
            for column in node["payload"]["columns"]:
                for item in column.get("inline_enum_values", []):
                    result.dimensions.add(
                        (ref, column["name"], item["physical_value"], item["display_label"])
                    )
        elif inputs["policy"]["project_type"] == "warehouse" and (value := binding_literal(node)):
            role = node["payload"].get("role_alias") or "default"
            result.dimensions.add((ref, role, value, value.casefold()))
    if not inputs["chunks"]:
        return result
    tokenize = compile_terms(inputs["dictionary"], cfg["tokenizer_version"])
    for chunk in inputs["chunks"]:
        key = "chunk", chunk["id"]
        ref = chunk["source"]
        if key in result.members or ref not in names:
            raise ValueError("Invalid chunk identifier or anchor")
        kind, name, aliases = names[ref]
        body = chunk["text"]
        if kind == "knowledge":
            aliases = sorted(set([*aliases, *chunk["heading_path"]]))
        searchable = " ".join([name, ref, *aliases, body])
        tokens = " ".join(tokenize(searchable))
        card = dict(kind=kind, name=name, aliases=aliases, source_ref=ref, body=body, tokens=tokens)
        card_hash = _hash([cfg["card_version"], cfg["tokenizer_version"], card])
        result.cards[card_hash] = card
        embedding = dict(card_hash=card_hash, **model)
        embedding_hash = _hash(embedding)
        result.embeddings[embedding_hash] = embedding
        result.members[key] = (chunk, card_hash, embedding_hash)
    return result


def _vector_hash(vector, dim):
    if (
        not isinstance(vector, list)
        or len(vector) != dim
        or not all(type(n) in (int, float) and abs(n) <= 3.4028234663852886e38 for n in vector)
    ):
        raise ValueError("Invalid embedding")
    # pgvector's binary representation has two network-order int16s before the float32s.
    raw = struct.pack(f"!hh{dim}f", dim, 0, *vector)
    if not any(struct.unpack_from(f"!{dim}f", raw, 4)):
        raise ValueError("Zero embedding")
    return hashlib.sha256(raw).hexdigest()


def write_candidate(
    builder: Engine,
    job: ClaimedJob,
    version: str,
    inputs: dict,
    embed: Callable[[list[str]], list[list[float]]],
) -> int:
    """Release the pooled connection before inference. Revalidate on the write connection."""
    data = _project(inputs)
    pid = job.project_id
    with Session(builder) as s, s.begin():
        _attempt(s, job, version, inputs)
        hashes = dict(
            s.execute(
                text("""
            SELECT embedding_hash,vector_hash FROM semantica_search.knowledge_embeddings
             WHERE project_id=:pid AND embedding_hash=ANY(:keys)
        """),
                dict(pid=pid, keys=list(data.embeddings)),
            ).all()
        )
    reused = sum(embedding in hashes for _, _, embedding in data.members.values())
    fresh = []
    config = inputs["index_config"]
    for keys in batched(sorted(data.embeddings.keys() - hashes.keys()), config["batch_size"]):
        texts = [data.cards[data.embeddings[k]["card_hash"]]["body"] for k in keys]
        for key, vector in zip(keys, embed(texts), strict=True):
            hashes[key] = _vector_hash(vector, config["dim"])
            fresh.append(
                dict(
                    pid=pid,
                    embedding_hash=key,
                    **data.embeddings[key],
                    vector_hash=hashes[key],
                    embedding=_json(vector),
                )
            )
    with Session(builder) as s, s.begin():
        _attempt(s, job, version, inputs)
        s.execute(
            text("""
            INSERT INTO semantica_search.knowledge_candidates
              (project_id,release_id,job_id,attempt,manifest_sha256,content_sha256)
            VALUES (:pid,:rid,:job,:attempt,:manifest,:content)
        """),
            dict(
                pid=pid,
                rid=version,
                job=job.job_id,
                attempt=job.attempt,
                manifest=job.input_version,
                content=_hash(hashes),
            ),
        )
        # A cached embedding already references its immutable card in this project.
        if fresh:
            s.execute(
                text("""
                INSERT INTO semantica_search.knowledge_search_cards
                  (project_id,card_hash,kind,name,aliases,source_ref,body,tokens)
                VALUES (:pid,:key,:kind,:name,:aliases,:source_ref,:body,:tokens)
                ON CONFLICT DO NOTHING
            """),
                [
                    dict(pid=pid, key=k, **data.cards[k])
                    for k in sorted(row["card_hash"] for row in fresh)
                ],
            )
            s.execute(
                text("""
                INSERT INTO semantica_search.knowledge_embeddings
                  (project_id,embedding_hash,card_hash,model,model_version,dim,
                   preprocessing_version,embedding,vector_hash)
                VALUES (:pid,:embedding_hash,:card_hash,:model,:model_version,:dim,
                        :preprocessing_version,CAST(:embedding AS public.vector),:vector_hash)
                ON CONFLICT DO NOTHING
            """),
                fresh,
            )
        if data.members:
            s.execute(
                text("""
                INSERT INTO semantica_search.knowledge_release_items
                  (project_id,release_id,partition,item_id,source,card_hash,embedding_hash)
                VALUES (:pid,:rid,:part,:item,CAST(:source AS jsonb),:card,:embedding)
            """),
                [
                    dict(
                        pid=pid, rid=version, part=p, item=i, source=_json(row), card=c, embedding=e
                    )
                    for (p, i), (row, c, e) in data.members.items()
                ],
            )
        if proofs := inputs.get("join_proofs"):
            s.execute(
                text("""
                INSERT INTO semantica_search.zone_c_approved_join_proofs
                  (project_id,release_id,item_id,revision,proof)
                VALUES (:pid,:rid,:item,:rev,CAST(:proof AS jsonb))
            """),
                [
                    dict(
                        pid=pid, rid=version, item=key, rev=value["decision_id"], proof=_json(value)
                    )
                    for key, value in proofs.items()
                ],
            )
        if data.dimensions:
            s.execute(
                text("""
                INSERT INTO semantica_search.knowledge_dim_values
                  (project_id,release_id,item_id,role,code,label)
                VALUES (:pid,:rid,:item,:role,:code,:label)
            """),
                [
                    dict(pid=pid, rid=version, item=i, role=r, code=c, label=label)
                    for i, r, c, label in data.dimensions
                ],
            )
    return reused


def _verify(session, version, inputs, job=None):
    scope = dict(pid=inputs["project_id"], rid=version)
    candidate = session.execute(
        text("""
        SELECT job_id,attempt,manifest_sha256,content_sha256
          FROM semantica_search.knowledge_candidates
         WHERE project_id=:pid AND release_id=:rid
    """),
        scope,
    ).one_or_none()
    if not candidate:
        raise MissingIndex("Candidate no longer retained")
    if (
        candidate.manifest_sha256 != _hash(inputs)
        or job
        and (candidate.job_id, candidate.attempt) != (job.job_id, job.attempt)
    ):
        raise ValueError("Missing or mismatched PostgreSQL candidate")
    data = _project(inputs)
    hashes = {}
    # Each content key is unique. Keep both lookups correlated even when stale
    # project statistics would make a repeated project-wide scan look cheap.
    for row in session.execute(
        text("""
        SELECT i.partition,i.item_id,i.source,i.card_hash,i.embedding_hash,
               c.kind,c.name,c.aliases,c.source_ref,c.body,c.tokens,
               e.model,e.model_version,e.dim,e.preprocessing_version,
               encode(sha256(public.vector_send(e.embedding)),'hex') AS vector_hash
          FROM semantica_search.knowledge_release_items i
          LEFT JOIN LATERAL (
            SELECT kind,name,aliases,source_ref,body,tokens
              FROM semantica_search.knowledge_search_cards
             WHERE project_id=i.project_id AND card_hash=i.card_hash
             LIMIT 1
          ) c ON true
          LEFT JOIN LATERAL (
            SELECT model,model_version,dim,preprocessing_version,embedding
              FROM semantica_search.knowledge_embeddings
             WHERE project_id=i.project_id AND embedding_hash=i.embedding_hash
               AND card_hash=i.card_hash
             LIMIT 1
          ) e ON true
         WHERE i.project_id=:pid AND i.release_id=:rid
    """),
        scope,
    ).mappings():
        key = row["partition"], row["item_id"]
        if data.members.pop(key, None) != (row["source"], row["card_hash"], row["embedding_hash"]):
            raise ValueError("Unexpected release member")
        if key[0] == "chunk":
            embedding = row["embedding_hash"]
            for expected in (data.cards[row["card_hash"]], data.embeddings[embedding]):
                if any(row[k] != v for k, v in expected.items()):
                    raise ValueError("Missing or corrupt search content")
            hashes[embedding] = row["vector_hash"]
    dims = set(
        session.execute(
            text("""
        SELECT item_id,role,code,label FROM semantica_search.knowledge_dim_values
         WHERE project_id=:pid AND release_id=:rid
    """),
            scope,
        )
    )
    if data.members or _hash(hashes) != candidate.content_sha256 or data.dimensions != dims:
        raise ValueError("Incomplete PostgreSQL release")
    verify_proofs(session, scope, inputs)


def verify_proofs(session, scope, inputs, *, visible_only=False):
    """Check the sealed proof rows in the same authorized transaction as the index."""
    proofs = inputs.get("join_proofs", {})
    expected = {(ref, value["decision_id"]): value for ref, value in proofs.items()}
    actual = {
        (ref, rev): value
        for ref, rev, value in session.execute(
            text("""
        SELECT item_id,revision,proof FROM semantica_search.zone_c_approved_join_proofs
         WHERE project_id=:pid AND release_id=:rid
    """),
            scope,
        )
        if not visible_only or ref in proofs
    }
    if actual != expected:
        raise ValueError("Missing or mismatched join proof")


def verify_candidate(builder: Engine, job: ClaimedJob, version: str, inputs: dict) -> None:
    with Session(builder) as s, s.begin():
        _attempt(s, job, version, inputs)
        # Acquire the conflicting lock before beginning a fresh readback statement.
        s.execute(
            text("""
            UPDATE semantica_search.knowledge_candidates SET sealed=true
             WHERE project_id=:pid AND release_id=:rid AND NOT sealed
        """),
            dict(pid=job.project_id, rid=version),
        )
        _verify(s, version, inputs, job)


def publish(session: Session, job: ClaimedJob, version: str, inputs: dict) -> None:
    """Called after the lease fence, in the same transaction as the pointer change."""
    _attempt(session, job, version, inputs, publishing=True)
    # Immutable after verification. Keep the pointer transaction independent of index size.
    if not session.scalar(
        text("""
        SELECT 1 FROM semantica_search.knowledge_candidates
         WHERE project_id=:pid AND release_id=:rid AND job_id=:jid AND attempt=:attempt
           AND sealed AND manifest_sha256=:fingerprint
    """),
        dict(
            pid=job.project_id,
            rid=version,
            jid=job.job_id,
            attempt=job.attempt,
            fingerprint=job.input_version,
        ),
    ):
        raise ValueError("Expected a sealed candidate")
    session.execute(
        text("""
        INSERT INTO semantica_search.releases(project_id,release_id) VALUES (:pid,:rid)
    """),
        dict(pid=job.project_id, rid=version),
    )


def verify_release(
    engine: Engine,
    user_id: str,
    project_id: str,
    version: str,
    inputs: dict,
    *,
    permission: SearchPermission = "builds:manage",
) -> None:
    with Session(engine) as s, s.begin():
        _authorize(s, project_id, user_id, version, building=False, permission=permission)
        if inputs["project_id"] != project_id or baseline(s, project_id, version) != inputs:
            raise ValueError("Release manifest mismatch")
        _verify(s, version, inputs)


def collect_release(builder: Engine, user_id: str, project_id: str, version: str) -> bool:
    """Drop only failed or superseded attempts. Keep shared content and every published release."""
    with Session(builder) as s, s.begin():
        _authorize(s, project_id, user_id, version)
        return (
            s.execute(
                text("""
            DELETE FROM semantica_search.knowledge_candidates c
             USING public.background_jobs j
             WHERE c.project_id=:pid AND c.release_id=:rid
               AND (c.project_id,c.job_id)=(j.project_id,j.job_id)
               AND (c.attempt<j.attempt OR (c.attempt=j.attempt AND j.state='failed'))
               AND NOT EXISTS (SELECT 1 FROM public.knowledge_builds b
                                WHERE b.project_id=c.project_id AND b.release_id=c.release_id)
        """),
                dict(pid=project_id, rid=version),
            ).rowcount
            == 1
        )
