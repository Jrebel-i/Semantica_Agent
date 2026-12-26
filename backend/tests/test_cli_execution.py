import hashlib
import secrets

import pytest
from native_query_helpers import choose_cli
from sqlalchemy import select
from test_chat_sessions import data
from test_join_proofs import report
from test_mcp_metadata import URL, search_warehouse
from test_native_scoped_metrics import PAIR_SQL, approved_pair
from test_project_mcp import ACCOUNTS, account, call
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
    approved_pair(warehouse)
    data(client.put(KEY, json=dict(dev_key=secrets.token_urlsafe(24))))
    token, _ = account(client, "local", "proj_dw", scope="knowledge_and_query")
    headers = choose_cli(client, token)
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
        return call(client, h, name, url=URL, **{**ARGS, "sql": PAIR_SQL, **changes})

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


def test_cli_listing_uses_public_summary_only(ready):
    from semantica_agent.modules.query.plans import QueryPlan

    client, _, _, _, calls, factory = ready
    with factory.begin() as db:
        slot = db.scalars(select(QueryPlan)).one()
        slot.validation = dict(slot.validation, future_private_field="internal-canary")
    (item,) = data(client.get(PLANS + PID))["items"]
    assert "internal-canary" not in str(item) and "manifest" not in item["plan_summary"]
    assert item["plan_summary"]["origin_digest"] and calls == []


def test_owner_must_confirm_exact_session_and_plan_before_download(ready):
    client, h, token, ask, calls, factory = ready
    assert ask()["isError"] and not calls
    for change in [dict(sql=PAIR_SQL + " LIMIT 1"), dict(dialect="Doris")]:
        old = confirm(client)
        assert ask(**change)["isError"] and ask()["isError"] and not calls
        assert not data(client.get(PLANS + PID))["items"]
        fresh = ask("validate_sql")["structuredContent"]["plan_summary"]
        assert fresh["version"] != old["plan_id"]
    plan = confirm(client)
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
    targets = {fmt: path + "&format=" + fmt for fmt in ("csv", "parquet")}
    for fmt, target in targets.items():
        assert ask()["structuredContent"] == output and len(calls) == 1
        assert client.get(target, headers=other).status_code == 404
        assert client.get(target).status_code in (401, 403)
        res = client.get(target, headers=h)
        assert res.status_code == 200
        assert hashlib.sha256(res.content).hexdigest() == output[fmt + "_sha256"]
    assert client.delete(ACCOUNTS + "/" + plan["sa_id"]).is_success
    for target in targets.values():
        assert client.get(target, headers=h).status_code == 401
    assert len(calls) == 1


def test_cli_disabled_metric_replay_and_raw_payment_sum_never_submit(ready):
    from test_native_scoped_metrics import GMV, SELECT, TOTAL

    from semantica_agent.modules.builds.models import Build, RuntimeDisable

    client, _, _, ask, calls, factory = ready
    selected = confirm(client)
    summary = selected["plan_summary"]
    assert summary["target_refs"] == [TOTAL] and GMV in summary["refs"]
    with factory.begin() as db:
        job = db.scalar(select(Build.job_id).where(Build.release_id == summary["release_id"]))
        db.add(
            RuntimeDisable(
                project_id="proj_dw", ref=GMV, reasons='["退款规则冲突"]', source_job_id=job
            )
        )
    assert ask()["isError"] and calls == []
    url = PLANS + "/" + summary["version"] + "/confirm" + PID
    assert (
        client.post(
            url, json=dict(version=summary["version"], sha256=summary["sha256"])
        ).status_code
        == 409
    )
    assert ask("validate_sql", sql=SELECT, selected_refs=[])["isError"]
    checked = ask("validate_sql", sql=SELECT)["structuredContent"]
    assert not checked["valid"] and "plan_summary" not in checked
    assert not data(client.get(PLANS + PID))["items"]
    assert ask(sql=SELECT)["isError"] and ask()["isError"] and calls == []


def test_revalidation_and_withdrawn_join_cannot_consume_confirmation(ready, monkeypatch):
    from test_join_proofs import JOIN

    from semantica_agent.modules.query import plans

    client, _, _, ask, calls, factory = ready
    confirm(client)
    assert ask("validate_sql")["structuredContent"]["valid"]
    assert ask()["isError"] and not calls
    confirm(client)
    # #50, #121. Evidence can change after rechecking and before the locked submission.
    current = plans.submission_scope
    for change in ("direction", "keys", "batch"):
        with monkeypatch.context() as patch:
            checked = []

            def drift(*args, change=change, checked=checked):
                view = current(*args)
                scope = view["join_proofs"][JOIN]["scope"]
                if change == "direction":
                    scope["tables"].reverse()
                elif change == "keys":
                    scope["keys"].clear()
                else:
                    scope["batch_id"] = "other"
                checked.append(change)
                return view

            patch.setattr(plans, "submission_scope", drift)
            assert ask()["isError"] and not calls
            assert checked == [change]
            with factory() as db:
                assert db.scalar(select(Execution)) is None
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
    other, _ = account(client, "peer", "proj_dw", scope="knowledge_and_query", headers=peer)
    stolen = {**h, "Authorization": other["Authorization"]}
    target = "/api/v1/chat/queries/" + key + "/workspace" + PID + "&format=csv"
    assert client.get(target, headers=stolen).status_code == 404
    assert client.delete(URL, headers=h).status_code == 204
    assert client.get(target, headers=h).status_code == 404


def test_ambiguous_plan_id_never_grants_authority(ready):
    from semantica_agent.modules.query.plans import QueryPlan

    client, h, token, ask, calls, factory = ready
    second = choose_cli(client, token)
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


@pytest.mark.parametrize(
    ("fmt", "first"),
    [
        ("csv", "before"),
        ("parquet", "before"),
        ("csv", "during"),
        ("parquet", "during"),
        ("csv", "listing"),
    ],
)
def test_workspace_remembers_damaged_approval_even_when_read_is_denied(
    ready, monkeypatch, fmt, first
):
    """The first observer may be the plan list or either side of the file integrity check."""
    import json

    from test_native_scoped_metrics import TOTAL

    from semantica_agent.modules.builds.models import RuntimeDisable
    from semantica_agent.modules.builds.policy import baseline
    from semantica_agent.modules.distillation.models import DistillationRevision
    from semantica_agent.modules.query import result_store

    client, headers, _, ask, calls, factory = ready
    plan = confirm(client)
    result = ask()["structuredContent"]
    url = "/api/v1/chat/queries/" + result["query_exec_id"] + "/workspace" + PID + "&format="
    response = client.get(url + fmt, headers=headers)
    assert response.status_code == 200
    assert hashlib.sha256(response.content).hexdigest() == result[fmt + "_sha256"]
    pid = "proj_dw"
    with factory() as db:
        view = baseline(db, pid, plan["plan_summary"]["release_id"])
        record = next(r for r in view["evidence_manifest"] if r["entity_ref"] == TOTAL)
        assert db.get(RuntimeDisable, (pid, TOTAL)) is None
        revision_id = db.scalars(
            select(DistillationRevision.revision_id).filter_by(
                project_id=pid, proposal_id=record["proposal_id"], revision=record["revision"]
            )
        ).one()

    def damage():
        with factory.begin() as db:
            revision = db.get(DistillationRevision, revision_id)
            assert revision.evidence_sha256 == record["evidence_sha256"]
            revision.evidence_sha256 = "0" * 64

    def denied(extension):
        response = client.get(url + extension, headers=headers)
        assert response.status_code == 409 and response.json()["code"] == "QUERY_PLAN_STALE"
        assert "X-Content-SHA256" not in response.headers and len(calls) == 1

    if first == "during":
        verify = result_store.verified_file

        def damage_after_verification(*args):
            stream = verify(*args)
            damage()
            return stream

        with monkeypatch.context() as patch:
            patch.setattr(result_store, "verified_file", damage_after_verification)
            denied(fmt)
    else:
        damage()
        if first == "listing":
            assert data(client.get(PLANS + PID))["items"] == []
        else:
            denied(fmt)

    # Restoring the raw field cannot take the place of a new approval.
    with factory.begin() as db:
        db.get(DistillationRevision, revision_id).evidence_sha256 = record["evidence_sha256"]
        disabled = db.get(RuntimeDisable, (pid, TOTAL))
    for extension in ("csv", "parquet"):
        denied(extension)
    assert disabled is not None
    (reason,) = json.loads(disabled.reasons)
    assert reason["cause_code"] == "evidence_damaged"
    assert reason["approvals"] == [[record["proposal_id"], record["revision"]]]
