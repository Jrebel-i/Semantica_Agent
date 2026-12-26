from decimal import Decimal
from itertools import combinations_with_replacement, product

import pytest
from hypothesis import example, given
from hypothesis import strategies as st
from test_chat_sandbox import pod as pod
from test_chat_sessions import data
from test_query_execution import card as card
from test_query_execution import warehouse as warehouse
from test_query_results import complete
from test_query_worker import confirmed as confirmed


def test_recreate_analysis_without_resubmission(card, confirmed, pod, monkeypatch, tmp_path):
    from test_personal_model_pool import RUNNERS

    client, base, _, _ = card
    rows = [dict(name="somebody", amount=Decimal("1.25")) for _ in range(20)]
    rows.append(dict(name="private-name", amount=Decimal("100.00")))
    status, key = complete(confirmed, rows)
    assert status == "succeeded"
    runtime, cluster = pod
    state = client.app.state
    runtime.image = "other-default"
    state.chat_sandbox = runtime

    def forbid(**kwargs):
        raise AssertionError("analysis must not query again")

    confirmed[1].submit_personal_query = forbid
    target = "/api/v1/chat/queries/" + key + "/analyze?project_id=proj_dw"

    def fail(*args):
        raise RuntimeError("private error")

    runtime.analysis_pipe = fail
    catalog = state.settings.chat_sandbox
    alternatives = [entry for entry in catalog.runner_images if entry.agent_id == "pi"]
    assert alternatives
    for build in (None, *alternatives):
        if build:
            change = dict(
                candidate_version=build.pinned_version,
                candidate_image_digest=build.build()["image_digest"],
            )
            assert data(client.post(RUNNERS + "/pi/verify", json=change))["runner"]["selectable"]
        failed = data(client.post(target))
        assert failed["status"] == "failed" and not failed["columns"]
        assert "private" not in str(failed)
        image = build.image if build else catalog.image
        assert cluster.created[-1]["spec"]["containers"][0]["image"] == image
        assert len(cluster.deleted) == len(cluster.created)

    def analyse(name, header, stream):
        import json
        from io import BytesIO

        from semantica_agent.modules.chat.analyze_result import analyze

        return analyze(
            BytesIO(json.dumps(header).encode() + b"\n" + stream.read()), tmp_path / "results"
        )

    runtime.analysis_pipe = analyse
    result = data(client.post(target))
    assert result["status"] == "completed", result
    assert result["total_rows"] == 21 and result["query_exec_id"] == key
    assert Decimal(result["columns"][1]["sum"]) == 125
    assert result["columns"][0]["count"] == 21 and result["columns"][0]["sum"] is None
    assert "private-name" not in str(result)
    assert data(client.get(base + "/queries"))["executions"][0]["analysis"] == result
    assert data(client.post(target)) == result
    assert len(cluster.created) == len(cluster.deleted) == 2 + len(alternatives)
    assert cluster.created[-1]["spec"]["containers"][0]["image"] == alternatives[-1].image
    assert all("private" not in str(p) for p in cluster.created)
    from semantica_agent.modules.query.execution import Execution
    from semantica_agent.modules.query.result_store import directory

    with card[3]() as db:
        folder = directory(state.settings, key, db.get(Execution, key).result_manifest["token"])
    (folder / "data.parquet").unlink()
    assert data(client.get(base + "/queries"))["executions"][0]["analysis"] is None
    assert client.post(target).status_code == 409
    session = base.split("/messages/")[0]
    data(client.patch(session, json={"lifecycle": "archived"}))
    assert client.post(target).status_code == 409
    data(client.delete(session))
    assert client.post(target).status_code == 404


def test_owner_only_and_archive_fences_late_results(card, confirmed, pod):
    from test_agent_runners_and_probes import _seed_user

    client, base, _, _ = card
    status, key = complete(confirmed, [dict(name="private", amount=2)])
    assert status == "succeeded"
    target = "/api/v1/chat/queries/" + key + "/analyze?project_id=proj_dw"
    state = client.app.state
    runtime, cluster = pod
    runtime.image = state.settings.chat_sandbox.image
    state.chat_sandbox = runtime
    peer = _seed_user(state.settings, user_id="peer_admin", username="peer", role_id="admin")
    assert client.post(target, headers=peer).status_code == 404
    assert client.post(target.replace("proj_dw", "another")).status_code == 404
    assert not cluster.created
    session = base.split("/messages/")[0]
    events = []

    def archive(name, header, stream):
        events.append(data(client.post(target))["status"])
        data(client.patch(session, json={"lifecycle": "archived"}))
        events.append(name in cluster.deleted)
        return dict(
            header,
            columns=[
                dict(name=c, count=1, nulls=0, sum=None, min=None, max=None, mean=None)
                for c in ("name", "amount")
            ],
        )

    runtime.analysis_pipe = archive
    response = client.post(target)
    assert response.status_code == 409 and events == ["running", True]
    assert len(cluster.created) == 1
    history = data(client.get(base + "/queries"))["executions"][0]
    assert history["analysis"]["status"] == "failed"
    assert history["analysis"]["error_code"] == "ANALYSIS_INTERRUPTED"
    assert history["analysis"]["columns"] == []


def test_corrupt_parquet_does_not_reach_pod(card, confirmed, pod):
    from semantica_agent.modules.query.execution import Execution
    from semantica_agent.modules.query.result_store import directory

    client, _, _, factory = card
    status, key = complete(confirmed, [dict(name="private", amount=2)])
    assert status == "succeeded"
    target = "/api/v1/chat/queries/" + key + "/analyze"
    runtime, cluster = pod
    state = client.app.state
    runtime.image = state.settings.chat_sandbox.image
    state.chat_sandbox = runtime
    with factory() as db:
        folder = directory(state.settings, key, db.get(Execution, key).result_manifest["token"])
    (folder / "data.parquet").write_bytes(b"wrong")
    assert client.post(target).status_code == 409
    assert not cluster.created


def test_output_rejects_foreign_identity_counts_and_details():
    from semantica_agent.modules.chat.analysis import _validate

    header = dict(query_exec_id="abcd", sha256="digest", total_rows=24)
    stats = dict(name="amount", count=20, nulls=4, sum="40", min="1", max="3", mean="2")
    for change in (
        dict(count=19),
        dict(sum="10"),
        dict(name="x"),
        dict(rows=["secret"]),
        dict(mean="1.6"),
        dict(sum="NaN"),
    ):
        with pytest.raises(ValueError):
            _validate(dict(header, columns=[{**stats, **change}]), header, dict(columns=["amount"]))
    with pytest.raises(ValueError):
        _validate(dict(header, columns=[stats], sha256="other"), header, dict(columns=["amount"]))


def test_both_extrema_must_be_attainable_at_the_reported_count_and_sum():
    from semantica_agent.modules.chat.analysis import _validate
    from semantica_agent.modules.chat.analyze_result import _mean

    domain = range(-2, 3)
    for count in range(1, 5):
        possible = {
            (values[0], values[-1], sum(values))
            for values in combinations_with_replacement(domain, count)
        }
        header = dict(query_exec_id="abcd", sha256="digest", total_rows=count)
        for low, high, total in product(domain, domain, range(-2 * count, 2 * count + 1)):
            column = dict(
                name="amount",
                count=count,
                nulls=0,
                min=str(low),
                max=str(high),
                sum=str(total),
                mean=str(_mean(Decimal(total), count)),
            )
            try:
                _validate(dict(header, columns=[column]), header, dict(columns=["amount"]))
                accepted = True
            except ValueError:
                accepted = False
            assert accepted == ((low, high, total) in possible), column


def test_real_pipe_and_abandoned_attempt_recovery(card, confirmed, pod, tmp_path):
    import sys

    from semantica_agent.modules.query.execution import Execution

    client, _, _, factory = card
    status, key = complete(confirmed, [dict(name="label", amount=Decimal("3.55"))])
    assert status == "succeeded"
    target = "/api/v1/chat/queries/" + key + "/analyze"
    runtime, cluster = pod
    state = client.app.state
    runtime.image = state.settings.chat_sandbox.image
    state.chat_sandbox = runtime
    with factory.begin() as db:
        row = db.get(Execution, key)
        row.analysis = dict(
            query_exec_id=key,
            total_rows=1,
            status="running",
            columns=[],
            error_code=None,
            started=0,
            attempt="analysis_early",
        )
    runtime.command = [
        sys.executable,
        "-c",
        """import sys
from pathlib import Path
from semantica_agent.modules.chat.analyze_result import main
assert sys.argv[2:4]==['exec','-i']
assert sys.argv[-3:]==['python','-I','/opt/analyze_result.py']
raise SystemExit(main(Path(sys.argv[1])))""",
        str(tmp_path / "results"),
    ]
    result = data(client.post(target))
    assert result["status"] == "completed" and result["columns"][1]["sum"] == "3.55"
    assert len(cluster.created) == 1 and len(cluster.deleted) == 2
    assert (tmp_path / "results" / (key + ".parquet")).is_file()


@given(st.integers(1, 3), st.integers(5, 76), st.sampled_from(["", "-"]))
@example(1, 6, "")
def test_rounded_mean_may_fall_outside_exact_range(digit, scale, sign):
    from semantica_agent.modules.chat.analysis import _validate

    header = dict(query_exec_id="abcd", sha256="digest", total_rows=3)
    whole = sign + str(digit) + "0" * 75
    suffix = "." + "0" * (scale - 1)
    bounds = sorted((whole + suffix + "1", whole + suffix + "2"), key=Decimal)
    c = dict(
        name="amount",
        count=3,
        nulls=0,
        sum=sign + str(digit * 3) + "0" * 75 + suffix + "4",
        min=bounds[0],
        max=bounds[1],
        mean=whole,
    )
    _validate(dict(header, columns=[c]), header, dict(columns=["amount"]))
    with pytest.raises(ValueError):
        _validate(dict(header, columns=[dict(c, mean=bounds[0])]), header, dict(columns=["amount"]))


@pytest.mark.parametrize("returned", [False, True])
def test_logout_during_analysis_allows_immediate_retry(card, confirmed, pod, monkeypatch, returned):
    from semantica_agent.core.errors import AppError
    from semantica_agent.modules.chat import analysis

    client, base, _, _ = card
    _, key = complete(confirmed, [dict(name="private", amount=2)])
    target = "/api/v1/chat/queries/" + key + "/analyze"
    runtime, cluster = pod
    runtime.image = client.app.state.settings.chat_sandbox.image
    client.app.state.chat_sandbox = runtime

    def expired(request, *, project_id):
        assert project_id == "proj_dw"
        raise AppError(status_code=401, code="LOGIN_REQUIRED", message="请登录")

    def logout(name, header, stream):
        monkeypatch.setattr(analysis, "require_actor", expired)
        if returned:
            column = dict(count=1, nulls=0, sum=None, min=None, max=None, mean=None)
            return dict(header, columns=[dict(column, name=k) for k in ("name", "amount")])
        raise RuntimeError

    with monkeypatch.context() as monkeypatch:
        runtime.analysis_pipe = logout
        assert client.post(target).status_code == 401
    assert data(client.get(base + "/queries"))["executions"][0]["analysis"]["status"] == "failed"
    runtime.analysis_pipe = lambda *args: None
    assert data(client.post(target))["status"] == "failed"
    assert len(cluster.created) == 2
