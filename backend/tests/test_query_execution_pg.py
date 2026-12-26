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
    card = web.make_card(pg_warehouse)
    web.test_exact_confirmation_and_replay(card, monkeypatch, "Doris", "doris_ai")
    client, base, _, _ = card
    _check_result_ownership(client, base)


def _check_result_ownership(client, base):
    from test_agent_runners_and_probes import _seed_user
    from test_chat_sessions import data

    peer = _seed_user(
        client.app.state.settings, user_id="peer_admin", username="peer", role_id="admin"
    )
    (row,) = data(client.get(base + "/queries"))["executions"]
    path = "/api/v1/chat/queries/" + row["query_exec_id"]
    for fmt in ("csv", "json", "xlsx"):
        url = path + "/export?project_id=proj_dw&format=" + fmt
        denied = client.get(url, headers=peer)
        assert denied.status_code == 404
        assert client.get(url).status_code == 200
    denied = client.post(path + "/analyze?project_id=proj_dw", headers=peer)
    assert denied.status_code == 404
    data(client.delete(base.split("/messages/")[0]))
    assert client.get(path + "/export?project_id=proj_dw&format=csv").status_code == 404
