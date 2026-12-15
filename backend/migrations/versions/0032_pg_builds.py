"""Immutable project content, attempt-scoped members and published-only runtime visibility."""

import sqlalchemy as sa
from alembic import op

from semantica_agent.db.pg_scope_v1 import protect_table

revision = "0032_pg_builds"
down_revision = "0031_document_batches"

_SCHEMA = "semantica_search"
_CONTENT = ("knowledge_search_cards", "knowledge_embeddings")
_BOUND = (
    "knowledge_candidates",
    "knowledge_release_items",
    "knowledge_dim_values",
    "zone_c_approved_join_proofs",
)


def upgrade():
    op.add_column(
        "knowledge_builds",
        sa.Column("storage_backend", sa.String(16), nullable=False, server_default="legacy"),
    )
    conn = op.get_bind()
    if conn.dialect.name != "postgresql":
        return
    op.create_unique_constraint("uq_project_build", "knowledge_builds", ["project_id", "job_id"])
    op.execute("""
        CREATE TABLE semantica_search.knowledge_candidates (
          project_id varchar(48) REFERENCES semantica_search.projects,
          release_id varchar(32), job_id varchar(64) NOT NULL, attempt integer NOT NULL,
          sealed boolean NOT NULL DEFAULT false,
          manifest_sha256 varchar(64) NOT NULL, content_sha256 varchar(64) NOT NULL,
          PRIMARY KEY (project_id, release_id),
          FOREIGN KEY (project_id,job_id) REFERENCES public.knowledge_builds(project_id,job_id)
        )
    """)
    op.execute("""
        CREATE TABLE semantica_search.knowledge_search_cards (
          project_id varchar(48) REFERENCES semantica_search.projects,
          card_hash varchar(64), kind text NOT NULL, name text NOT NULL, aliases text[] NOT NULL,
          source_ref text NOT NULL, body text NOT NULL, tokens text NOT NULL,
          lexical tsvector GENERATED ALWAYS AS (to_tsvector('simple'::regconfig,tokens)) STORED,
          PRIMARY KEY (project_id,card_hash)
        )
    """)
    op.execute("""
        CREATE TABLE semantica_search.knowledge_embeddings (
          project_id varchar(48), embedding_hash varchar(64), card_hash varchar(64) NOT NULL,
          model text NOT NULL, model_version text NOT NULL, dim integer NOT NULL,
          preprocessing_version text NOT NULL, embedding public.vector NOT NULL,
          vector_hash varchar(64) NOT NULL,
          CHECK (vector_hash=encode(sha256(public.vector_send(embedding)),'hex')),
          CHECK (public.vector_dims(embedding)=dim AND public.vector_norm(embedding)>0),
          PRIMARY KEY (project_id,embedding_hash),
          UNIQUE (project_id,embedding_hash,card_hash),
          FOREIGN KEY (project_id,card_hash) REFERENCES semantica_search.knowledge_search_cards
        )
    """)
    op.execute("""
        CREATE TABLE semantica_search.knowledge_release_items (
          project_id varchar(48), release_id varchar(32), partition text, item_id text,
          source jsonb NOT NULL, card_hash varchar(64), embedding_hash varchar(64),
          CHECK ((partition='graph' AND embedding_hash IS NULL AND card_hash IS NULL)
             OR (partition='chunk' AND embedding_hash IS NOT NULL AND card_hash IS NOT NULL)),
          PRIMARY KEY (project_id,release_id,partition,item_id),
          FOREIGN KEY (project_id,release_id)
            REFERENCES semantica_search.knowledge_candidates ON DELETE CASCADE,
          FOREIGN KEY (project_id,embedding_hash,card_hash)
            REFERENCES semantica_search.knowledge_embeddings(project_id,embedding_hash,card_hash)
        )
    """)
    op.execute("""
        CREATE TABLE semantica_search.knowledge_dim_values (
          project_id varchar(48), release_id varchar(32), partition text DEFAULT 'graph'
            NOT NULL CHECK (partition='graph'), item_id text, role text, code text, label text,
          PRIMARY KEY (project_id,release_id,item_id,role,code,label),
          FOREIGN KEY (project_id,release_id,partition,item_id)
            REFERENCES semantica_search.knowledge_release_items ON DELETE CASCADE
        )
    """)
    op.execute("""
        CREATE TABLE semantica_search.zone_c_approved_join_proofs (
          project_id varchar(48), release_id varchar(32), partition text DEFAULT 'graph'
            NOT NULL CHECK (partition='graph'), item_id text, revision text, proof jsonb NOT NULL,
          PRIMARY KEY (project_id,release_id,item_id,revision),
          FOREIGN KEY (project_id,release_id,partition,item_id)
            REFERENCES semantica_search.knowledge_release_items ON DELETE CASCADE
        )
    """)
    # Writers share a lock on the owning candidate until their transaction ends.
    # Sealing takes the conflicting row lock before the final verification scan.
    op.execute("""
        CREATE FUNCTION semantica_search.guard_candidate() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog AS $$
        BEGIN
          IF TG_OP = 'UPDATE' THEN
            IF OLD.sealed OR NOT NEW.sealed THEN
              RAISE EXCEPTION 'Immutable candidate' USING ERRCODE='42501';
            END IF;
          ELSE
            PERFORM 1 FROM semantica_search.knowledge_candidates
             WHERE project_id=NEW.project_id AND release_id=NEW.release_id
               AND NOT sealed FOR SHARE;
            IF NOT FOUND THEN
              RAISE EXCEPTION 'Candidate closed' USING ERRCODE='42501';
            END IF;
          END IF;
          RETURN NEW;
        END
        $$
    """)
    op.execute("""
        CREATE TRIGGER guard_candidate BEFORE UPDATE ON semantica_search.knowledge_candidates
          FOR EACH ROW EXECUTE FUNCTION semantica_search.guard_candidate()
    """)
    for table in _BOUND[1:]:
        conn.execute(
            sa.DDL("""
            CREATE TRIGGER guard_candidate BEFORE INSERT ON %(fullname)s
            FOR EACH ROW EXECUTE FUNCTION semantica_search.guard_candidate()
        """).against(sa.Table(table, sa.MetaData(), schema=_SCHEMA))
        )
    for column in ("lexical", "aliases"):
        op.create_index(
            "ix_pg_" + column,
            "knowledge_search_cards",
            [column],
            schema=_SCHEMA,
            postgresql_using="gin",
        )
    op.create_index(
        "ix_pg_source", "knowledge_search_cards", ["project_id", "source_ref"], schema=_SCHEMA
    )
    for column in ("card_hash", "embedding_hash"):
        op.create_index(
            "ix_pg_" + column,
            "knowledge_release_items",
            ["project_id", "release_id", column],
            schema=_SCHEMA,
        )
    for table in (*_CONTENT, *_BOUND):
        protect_table(conn, table, release_bound=table in _BOUND)
        # The project/release scope already filters both sides. Runtime may only
        # see registered releases and cache entries reachable through their members.
        target = sa.Table(table, sa.MetaData(), schema=_SCHEMA)
        if table in _BOUND:
            conn.execute(
                sa.DDL("""
                CREATE POLICY write_candidate ON %(fullname)s AS RESTRICTIVE FOR INSERT
                WITH CHECK (NOT EXISTS (SELECT FROM semantica_search.releases))
            """).against(target)
            )
            policy = sa.DDL("""
                CREATE POLICY published_only ON %(fullname)s AS RESTRICTIVE FOR SELECT
                USING (CURRENT_USER='semantica_builder' OR
                       EXISTS (SELECT FROM semantica_search.releases))
            """)
        elif table == "knowledge_search_cards":
            policy = sa.DDL("""
                CREATE POLICY published_only ON %(fullname)s AS RESTRICTIVE FOR SELECT
                USING (CURRENT_USER='semantica_builder' OR EXISTS (
                  SELECT FROM semantica_search.knowledge_release_items i
                  WHERE i.card_hash=knowledge_search_cards.card_hash))
            """)
        else:
            policy = sa.DDL("""
                CREATE POLICY published_only ON %(fullname)s AS RESTRICTIVE FOR SELECT
                USING (CURRENT_USER='semantica_builder' OR EXISTS (
                  SELECT FROM semantica_search.knowledge_release_items i
                  WHERE i.embedding_hash=knowledge_embeddings.embedding_hash))
            """)
        conn.execute(policy.against(target))
    _retention(conn)


def _retention(conn):
    # A wall-clock timestamp assigned by the database at registration. Old
    # releases with no trustworthy timestamp cannot age out implicitly.
    op.add_column("knowledge_builds", sa.Column("pg_published_at", sa.DateTime(timezone=True)))
    op.execute("""
        CREATE FUNCTION semantica_search.stamp_publication() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog AS $$
        BEGIN
          NEW.pg_published_at := clock_timestamp();
          RETURN NEW;
        END
        $$
    """)
    op.execute("""
        CREATE TRIGGER stamp_publication BEFORE UPDATE OF release_id ON public.knowledge_builds
        FOR EACH ROW WHEN (OLD.release_id IS NULL AND NEW.release_id IS NOT NULL
                            AND NEW.storage_backend='postgresql')
        EXECUTE FUNCTION semantica_search.stamp_publication()
    """)
    op.execute("""
        CREATE TABLE semantica_search.release_holders (
          project_id varchar(48), release_id varchar(32), kind text,
          holder_id text, owner_id text,
          PRIMARY KEY (project_id,release_id,kind,holder_id,owner_id),
          FOREIGN KEY (project_id,release_id) REFERENCES semantica_search.releases,
          FOREIGN KEY (project_id,release_id) REFERENCES semantica_search.knowledge_candidates
        )
    """)
    protect_table(conn, "release_holders", release_bound=True)
    op.execute("""
        CREATE POLICY unpublished_only ON semantica_search.knowledge_candidates
        AS RESTRICTIVE FOR DELETE USING (NOT EXISTS (SELECT FROM semantica_search.releases)
          OR release_id::text = current_setting('semantica.retiring',true))
    """)

    for table in _CONTENT:
        conn.execute(
            sa.DDL("""
            CREATE POLICY retire_orphans ON %(fullname)s AS RESTRICTIVE FOR DELETE
            USING (NULLIF(current_setting('semantica.retiring',true),'') =
                   current_setting('semantica.release_id',true))
        """).against(sa.Table(table, sa.MetaData(), schema=_SCHEMA))
        )


def downgrade():
    if op.get_bind().dialect.name == "postgresql":
        op.drop_table("release_holders", schema=_SCHEMA)
        op.execute("DROP TRIGGER stamp_publication ON public.knowledge_builds")
        op.execute("DROP FUNCTION semantica_search.stamp_publication()")
        op.drop_column("knowledge_builds", "pg_published_at")
        op.execute("DROP POLICY published_only ON semantica_search.knowledge_embeddings")
        op.execute("DROP POLICY published_only ON semantica_search.knowledge_search_cards")
        for table in reversed((*_CONTENT, *_BOUND)):
            op.drop_table(table, schema=_SCHEMA)
        op.execute("DROP FUNCTION semantica_search.guard_candidate()")
        op.drop_constraint("uq_project_build", "knowledge_builds", type_="unique")
    op.drop_column("knowledge_builds", "storage_backend")
