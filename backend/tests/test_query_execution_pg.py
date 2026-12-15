"""Exercise the same confirmation boundary on a PostgreSQL-backed publication."""

import test_pg_store as store
import test_query_execution as web

from semantica_agent.modules.builds import indexes

pytestmark = store.pytestmark
sandbox_pg = store.sandbox_pg
pg_warehouse = store.pg_warehouse


def test_concurrent_confirmations_with_real_publication(pg_warehouse, monkeypatch):
    monkeypatch.setattr(
        indexes, "open_embedder", lambda *args: lambda texts: [[1, 2, 3] for _ in texts]
    )
    web.test_exact_confirmation_and_replay(web.make_card(pg_warehouse), monkeypatch)
