"""Two clients replay the same approved MCP request against PostgreSQL."""

from concurrent.futures import ThreadPoolExecutor

import test_cli_execution as cli
import test_pg_store as store

from semantica_agent.modules.builds import indexes

pytestmark = store.pytestmark
sandbox_pg = store.sandbox_pg
pg_warehouse = store.pg_warehouse


def test_cli_parallel_replays_claim_one_job(pg_warehouse, monkeypatch):
    monkeypatch.setattr(
        indexes, "open_embedder", lambda *args: lambda texts: [[1, 2, 3] for _ in texts]
    )
    client, _, _, ask, calls, _ = cli.setup(pg_warehouse, monkeypatch)
    cli.confirm(client)
    with ThreadPoolExecutor(2) as pool:
        futures = [pool.submit(ask) for _ in range(2)]
        results = [f.result() for f in futures]
    assert len(calls) == 1
    assert all(not r["isError"] for r in results), results
    assert results[0]["structuredContent"] == results[1]["structuredContent"]
