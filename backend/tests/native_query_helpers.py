"""Owner choices on native, reviewed GMV datasets."""

from native_adp_helpers import MODEL, commit_adp, data
from test_agent_runners_and_probes import DIGEST_PI_V1, FakeRunnerVerifier, runner_catalog
from test_chat_runs import API, KB, Pi
from test_cli_clarifications import resolve
from test_join_proofs import release
from test_mcp_metadata import URL, search_warehouse
from test_native_scoped_metrics import (
    GMV,
    OTHER,
    TOTAL,
    extension,
    files,
    prepare_tables,
    scoped,
    vendor,
)
from test_personal_model_pool import RUNNERS, SYNC, PersonalGateway, bind
from test_project_mcp import call

# Android is a required filter on both metrics, not a grouping dimension.
QUESTION = "统计一月 GMV"
PERIOD = "day_num BETWEEN '20260101' AND '20260131'"
FILTER = f" WHERE {PERIOD} AND client_os='android'"
TABLES = {GMV: "hive.air_dw.eligible_orders", OTHER: "hive.air_dw.other_orders"}


def sql(metric):
    return f"SELECT SUM(paid_cny) FROM {TABLES[metric]}{FILTER}"


def chat_path(client):
    state = client.app.state
    state.settings.chat_sandbox = runner_catalog()
    state.agent_runner_verifier = FakeRunnerVerifier()
    state.personal_model_gateway = PersonalGateway()
    data(client.get(RUNNERS))
    data(client.post(RUNNERS + "/pi/verify", json={"candidate_image_digest": DIGEST_PI_V1}))
    bind(client)
    data(client.post(SYNC))
    state.chat_sandbox = Pi()
    return API + "/" + data(client.post(API, json=dict(KB, project_id="proj_dw")))["session_id"]


def pair_message(client):
    from test_chat_runs import BODY, events
    from test_native_scoped_metrics import PAIR_SQL

    def stream(req):
        yield {"type": "ready"}
        yield {"type": "search"}
        yield {"type": "sql", "sql": PAIR_SQL}
        yield {"type": "completed"}

    path = chat_path(client) + "/messages"
    client.app.state.chat_sandbox.stream = stream
    response = client.post(
        path, json=dict(BODY, client_request_id="pair", content=TOTAL, dialect="Doris")
    )
    frames = events(response)
    assert "sql.validated" in response.text and "run.completed" in response.text, response.text[
        -800:
    ]
    return path + "/" + frames[0]["message_id"]


def ambiguous(warehouse, *, titles=("出票成交额", "主飞成交额")):
    client = warehouse[0]
    prepare_tables(warehouse, include_day=True)
    docs = scoped()
    docs[MODEL].pop("metrics")
    for ds, title in zip(docs[MODEL]["datasets"], titles, strict=True):
        ds["nonportable_extensions"] = vendor(grain=["order_code"])
        ds["fields"].append(dict(name="day_num", expression=dict(sql="day_num")))
        metric = ds["metrics"][0]
        metric["display_name"] = title
        if title.casefold() == "gmv":
            metric["ai_context"] = {"synonyms": [title + "Sales"]}
        extension(metric)["required_filters"] = [
            "day_num BETWEEN :start_day AND :end_day",
            "os_type='android'",
        ]
    commit_adp(client, files(docs))
    return release(warehouse)()


def choose_cli(client, token):
    headers = search_warehouse(client, token, "GMV")
    options = [dict(key=r, title=r, description=r, evidence_ref=r) for r in (GMV, OTHER, TOTAL)]
    reply = call(
        client, headers, "request_clarification", URL, question="选择成交金额", options=options
    )
    assert not reply["isError"], reply
    data(resolve(client, "proj_dw", reply["structuredContent"], TOTAL))
    return headers
