from concurrent.futures import ThreadPoolExecutor

import test_pg_store as store
from test_chat_sessions import data
from test_operations_audit import API, MEMBERS

pytestmark = store.pytestmark
sandbox_pg = store.sandbox_pg
pg_warehouse = store.pg_warehouse


def test_membership_changes_serialize_before_snapshot(pg_warehouse):
    client = pg_warehouse[0]
    version = data(client.get(MEMBERS))["members_version"]

    def save(_):
        return client.put(MEMBERS, json=dict(expected_version=version, members=[])).status_code

    with ThreadPoolExecutor(max_workers=2) as workers:
        assert sorted(workers.map(save, range(2))) == [200, 409]
    params = dict(project_id="proj_dw", action="project_members_updated")
    page = data(client.get(API, params=params))
    assert page["total"] == 1
    response = client.get(API + "/export", params=dict(params, cutoff=page["cutoff"]))
    assert response.status_code == 200 and page["items"][0]["audit_id"] in response.text
