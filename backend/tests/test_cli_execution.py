import hashlib
import secrets

import pytest
from sqlalchemy import select
from test_build_sources import prepare_warehouse
from test_chat_sessions import data
from test_join_proofs import approved, release, report
from test_mcp_metadata import URL, search_warehouse
from test_project_mcp import ACCOUNTS, call
from test_query_grain import SQL
from test_query_sample import KEY
from test_zone_b_publication import warehouse as warehouse

from semantica_agent.modules.query.execution import Execution
from semantica_agent.modules.warehouse.gateway import PollQueryResult, SubmitQueryResult

PLANS = "/api/v1/chat/plans"
PID = "?project_id=proj_dw"
QUESTION = "安卓端 os_platform_code"
ARGS = dict(sql=SQL + " AND d.os_platform_code = 'android'", dialect="Presto")


@pytest.fixture
def ready(warehouse, monkeypatch):
    return setup(warehouse, monkeypatch)


def setup(warehouse, monkeypatch):
    from semantica_agent.modules.query import worker

    client, gateway, factory, _ = warehouse
    prepare_warehouse(warehouse)
    approved(client)
    release(warehouse)
    data(client.put(KEY, json=dict(dev_key=secrets.token_urlsafe(24))))
    issued = data(
        client.post(
            ACCOUNTS,
            json=dict(
                project_id="proj_dw",
                name_suffix="local",
                scope="knowledge_and_query",
                expires_days=30,
            ),
        )
    )
    token = {
        "Authorization": "Bearer " + issued["client_secret"],
        "Accept": "application/json, text/event-stream",
    }
    headers = search_warehouse(client, token, QUESTION)
    monkeypatch.setattr(worker, "HttpDtbGatewayClient", lambda settings: gateway)
    calls = []

    def submit(**kw):
        assert kw["data_source"] == "presto-emr"
        calls.append(kw["sql"])
        return SubmitQueryResult(query_key="cli64")

    gateway.submit_personal_query = submit
    gateway.poll_query_result = lambda **kw: PollQueryResult(
        True, 1, ["count"], [{"count": n} for n in range(24)], 24
    )

    def invoke(name="execute_query", h=headers, **changes):
        return call(client, h, name, url=URL, **{**ARGS, **changes})

    validated = invoke("validate_sql")
    assert not validated["isError"], validated
    assert validated["structuredContent"]["valid"]
    return client, headers, token, invoke, calls, factory


def confirm(client):
    plans = data(client.get(PLANS + PID))["items"]
    assert len(plans) == 1
    plan = plans[0]
    assert plan["sa_name"] and plan["sql"] and plan["plan_summary"]["dialect"] == "Presto"
    assert plan["plan_summary"]["tables"]
    path = PLANS + "/" + plan["plan_id"] + "/confirm" + PID
    body = dict(version=plan["plan_id"], sha256=plan["plan_summary"]["sha256"])
    assert client.post(path, json=dict(body, sha256="0" * 64)).status_code == 409
    assert data(client.post(path, json=body))["confirmed"]
    return plan


def test_owner_must_confirm_exact_session_and_plan_before_download(ready):
    client, h, token, ask, calls, factory = ready
    assert ask()["isError"] and not calls
    plan = confirm(client)
    assert ask(sql=ARGS["sql"] + " LIMIT 1")["isError"] and ask(dialect="Doris")["isError"]
    other = search_warehouse(client, token, QUESTION)
    assert ask(h=other)["isError"] and not calls
    result = ask()
    assert not result["isError"], result
    output = result["structuredContent"]
    assert (
        output["status"] == "succeeded"
        and output["total_rows"] == 24
        and len(output["preview_rows"]) == 20
    )
    assert ask()["structuredContent"] == output and len(calls) == 1
    with factory() as db:
        assert db.scalars(select(Execution)).one().version == plan["plan_id"]
    path = "/api/v1/chat/queries/" + output["query_exec_id"] + "/workspace" + PID
    for fmt in ("csv", "parquet"):
        target = path + "&format=" + fmt
        assert client.get(target, headers=other).status_code == 404
        assert client.get(target).status_code in (401, 403)
        res = client.get(target, headers=h)
        assert res.status_code == 200
        assert hashlib.sha256(res.content).hexdigest() == output[fmt + "_sha256"]
    assert client.delete(ACCOUNTS + "/" + plan["sa_id"]).is_success
    assert client.get(target, headers=h).status_code == 401


def test_revalidation_and_withdrawn_join_cannot_consume_confirmation(ready):
    client, _, _, ask, calls, _ = ready
    confirm(client)
    assert ask("validate_sql")["structuredContent"]["valid"]
    assert ask()["isError"] and not calls
    confirm(client)
    report(client, kind="sample")
    assert not data(client.get(PLANS + PID))["items"]
    assert ask()["isError"] and not calls


def test_rollbacks_and_runtime_disable_fence_already_completed_execution(ready):
    from test_join_proofs import JOIN

    from semantica_agent.modules.builds.models import Build, Rollback, RuntimeDisable
    from semantica_agent.modules.iam.usecases import _utc_now

    client, h, _, ask, calls, factory = ready
    confirm(client)
    receipt = ask()["structuredContent"]
    key = receipt["query_exec_id"]
    target = "/api/v1/chat/queries/" + key + "/workspace" + PID + "&format=csv"
    with factory.begin() as db:
        row = db.get(Execution, key)
        release_id = row.validation["release_id"]
        uid = row.user_id
        job = db.scalar(select(Build.job_id).where(Build.release_id == release_id))
        db.add(
            RuntimeDisable(project_id="proj_dw", ref=JOIN, reasons='["damaged"]', source_job_id=job)
        )
    assert ask()["isError"] and client.get(target, headers=h).status_code == 409
    with factory.begin() as db:
        db.delete(db.get(RuntimeDisable, ("proj_dw", JOIN)))
        db.add(
            Rollback(
                rollback_id="rollback_test",
                project_id="proj_dw",
                previous=release_id,
                target=release_id,
                user_id=uid,
                created_at=_utc_now(),
            )
        )
    assert ask()["isError"] and client.get(target, headers=h).status_code == 409
    assert len(calls) == 1


def test_cross_user_cannot_approve_or_fetch_another_session(ready):
    from test_agent_runners_and_probes import _seed_user

    client, h, _, ask, _, _ = ready
    peer = _seed_user(
        client.app.state.settings, user_id="peer_admin", username="peer", role_id="admin"
    )
    plan = data(client.get(PLANS + PID))["items"][0]
    assert not data(client.get(PLANS + PID, headers=peer))["items"]
    path = PLANS + "/" + plan["plan_id"] + "/confirm" + PID
    body = dict(version=plan["plan_id"], sha256=plan["plan_summary"]["sha256"])
    for headers in [peer, h]:
        assert client.post(path, headers=headers, json=body).status_code in (401, 403, 409)
    assert ask()["isError"]
    confirm(client)
    key = ask()["structuredContent"]["query_exec_id"]
    data(client.put(KEY, headers=peer, json=dict(dev_key=secrets.token_urlsafe(24))))
    issued = data(
        client.post(
            ACCOUNTS,
            headers=peer,
            json=dict(
                project_id="proj_dw",
                name_suffix="peer",
                scope="knowledge_and_query",
                expires_days=30,
            ),
        )
    )
    stolen = {**h, "Authorization": "Bearer " + issued["client_secret"]}
    target = "/api/v1/chat/queries/" + key + "/workspace" + PID + "&format=csv"
    assert client.get(target, headers=stolen).status_code == 404
    assert client.delete(URL, headers=h).status_code == 204
    assert client.get(target, headers=h).status_code == 404


def test_ambiguous_plan_id_never_grants_authority(ready):
    from semantica_agent.modules.query.plans import QueryPlan

    client, h, token, ask, calls, factory = ready
    second = search_warehouse(client, token, QUESTION)
    assert ask("validate_sql", h=second)["structuredContent"]["valid"]
    with factory.begin() as db:
        one, two = db.scalars(select(QueryPlan)).all()
        version = one.validation["version"]
        sha = one.validation["sha256"]
        two.validation = dict(two.validation, version=version)
        two.cli_request = dict(two.cli_request, version=version)
    response = client.post(
        PLANS + "/" + version + "/confirm" + PID, json=dict(version=version, sha256=sha)
    )
    assert response.status_code == 409
    assert ask()["isError"] and ask(h=second)["isError"] and not calls


def test_revocation_during_workspace_verification_fences_bytes(ready, monkeypatch):
    from semantica_agent.modules.query import result_store

    client, h, _, ask, _, _ = ready
    plan = confirm(client)
    key = ask()["structuredContent"]["query_exec_id"]
    verify = result_store.verified_file

    def revoke(*args):
        stream = verify(*args)
        assert client.delete(ACCOUNTS + "/" + plan["sa_id"]).is_success
        return stream

    monkeypatch.setattr(result_store, "verified_file", revoke)
    path = "/api/v1/chat/queries/" + key + "/workspace" + PID + "&format=parquet"
    response = client.get(path, headers=h)
    assert response.status_code == 401 and "X-Content-SHA256" not in response.headers


def test_rotated_key_rejects_prior_workspace_and_replay(ready):
    client, h, _, ask, calls, _ = ready
    confirm(client)
    key = ask()["structuredContent"]["query_exec_id"]
    data(client.put(KEY, json=dict(dev_key=secrets.token_urlsafe(24))))
    path = "/api/v1/chat/queries/" + key + "/workspace" + PID + "&format=csv"
    assert client.get(path, headers=h).status_code == 409
    assert not data(client.get(PLANS + PID))["items"]
    assert ask()["isError"] and len(calls) == 1


def test_damaged_result_is_not_replayed_or_reissued(ready):
    from semantica_agent.modules.query.result_store import directory

    client, h, _, ask, calls, factory = ready
    confirm(client)
    key = ask()["structuredContent"]["query_exec_id"]
    with factory() as db:
        token = db.get(Execution, key).result_manifest["token"]
    (directory(client.app.state.settings, key, token) / "data.csv").write_text("partial")
    assert ask()["isError"] and len(calls) == 1
    path = "/api/v1/chat/queries/" + key + "/workspace" + PID + "&format=parquet"
    assert client.get(path, headers=h).status_code == 409
    with factory() as db:
        assert db.get(Execution, key).status == "failed"
