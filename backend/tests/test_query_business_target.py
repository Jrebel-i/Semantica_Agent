"""S17.9 public query boundaries, using reviewed native GMV and real worker jobs."""

import csv
import secrets
import sqlite3
import xml.etree.ElementTree as ET
from io import BytesIO, StringIO
from zipfile import ZipFile

import pytest
from native_adp_helpers import build_release, data, prepare
from native_query_helpers import chat_path
from native_search_helpers import SALES
from sqlalchemy import select
from test_chat_runs import BODY, events
from test_mcp_metadata import URL, search_warehouse
from test_native_knowledge_topics import commit, propose
from test_native_scenarios_pending import GMV, files, tree
from test_native_scoped_metrics import SELECT, TOTAL, derived, prepare_tables
from test_project_mcp import ACCOUNTS, call
from test_query_execution import damage_evidence
from test_query_sample import KEY
from test_zone_b_publication import warehouse as warehouse

from semantica_agent.modules.jobs.usecases import run_claimed_job
from semantica_agent.modules.query import worker
from semantica_agent.modules.query.execution import Execution
from semantica_agent.modules.query.plans import QueryPlan
from semantica_agent.modules.warehouse.gateway import PollQueryResult, SubmitQueryResult

NOTICE = "仅核对物理数据，未核验业务口径"


@pytest.fixture
def queries(warehouse, monkeypatch):
    from types import SimpleNamespace

    client, _, factory, _ = warehouse
    gateway = SimpleNamespace()
    state = client.app.state
    path = chat_path(client)
    data(client.put(KEY, json=dict(dev_key=secrets.token_urlsafe(24))))
    calls = []
    monkeypatch.setattr(worker, "HttpDtbGatewayClient", lambda settings: gateway)

    def submit(**kw):
        calls.append(kw["sql"])
        return SubmitQueryResult(query_key="gmv1")

    def poll(**kw):
        with sqlite3.connect(":memory:") as db:
            db.execute("CREATE TABLE eligible_orders (paid_cny INTEGER)")
            db.execute("INSERT INTO eligible_orders VALUES (19),(21),(NULL)")
            value = db.execute(calls[-1].replace("hive.air_dw.", "")).fetchone()[0]
        return PollQueryResult(True, 1, ["amount"], [{"amount": value}], 1)

    gateway.submit_personal_query = submit
    gateway.poll_query_result = poll

    def ask(question, sql=SELECT, *, explain=None):
        def stream(req):
            yield {"type": "ready"}
            context = yield {"type": "search"}
            if explain is not None:
                explain.append(context)
                yield {
                    "type": "text",
                    "text": "已核对定义。" + context["c_zone_hits"][0]["description"],
                }
            yield {"type": "sql", "sql": sql}
            yield {"type": "completed"}

        state.chat_sandbox.stream = stream
        response = client.post(
            path + "/messages",
            json=dict(
                BODY, client_request_id=secrets.token_hex(8), content=question, dialect="Doris"
            ),
        )
        frames = events(response)
        assert "run.failed" not in response.text, response.text[-800:]
        base = path + "/messages/" + frames[0]["message_id"]
        return base, frames

    def run(key):
        with factory() as db:
            job = db.get(Execution, key).job_id
        return run_claimed_job(state.engine, job, settings=state.settings)

    return ask, calls, run


def publish(warehouse, docs=None):
    client = warehouse[0]
    if docs is None:
        prepare(warehouse)
    else:
        prepare_tables(warehouse, routes=True)
    proposal = propose(client, files(docs or tree()))
    commit(client, proposal)
    version = build_release(client)

    def damage(code="missing_exception", ref=GMV):
        # Shared callers still name the former impact reasons. Exercise a live withdrawal.
        assert code in {"missing_exception", "business_conflict"}
        from semantica_agent.modules.distillation.models import DistillationRevision

        with warehouse[2].begin() as db:
            revision_id, original = damage_evidence(db, version, ref)

        def repair():
            with warehouse[2].begin() as db:
                db.get(DistillationRevision, revision_id).evidence_sha256 = original

        return repair

    return damage


def cli_query(client, query):
    issued = data(
        client.post(
            ACCOUNTS,
            json=dict(
                project_id="proj_dw",
                name_suffix="purpose",
                scope="knowledge_and_query",
                expires_days=30,
            ),
        )
    )
    token = {
        "Authorization": "Bearer " + issued["client_secret"],
        "Accept": "application/json, text/event-stream",
    }
    headers = search_warehouse(client, token, query)
    return lambda name, **kw: call(client, headers, name, url=URL, **kw)


def test_query_and_cli_ignore_grain_proofs_but_track_structure():
    from semantica_agent.modules.query.cli_business import _proofs
    from semantica_agent.modules.query.live_schema import catalog_from_manifest
    from semantica_agent.modules.query.targets import dependencies

    item = dict(status="valid", sql_eligible=True, batch_id="b", payload={}, sources=[])
    view = dict(
        quarantine={}, b_version="b", c_commit="c", grain_proofs={},
        evidence={
            GMV: dict(item, sources=["field:sales.amount"]),
            "field:sales.amount": dict(item, sources=["dataset:sales"]),
            "dataset:sales": dict(item, table_ref="hive.dw.sales"),
        },
    )

    def digests():
        schema = catalog_from_manifest(view)
        return dependencies(view, [GMV]), _proofs(view, GMV, [], schema)["grain_proof_digest"]

    original = digests()
    other = dict(source="verified_b1", columns=["id"], table_fqn="hive.dw.other",
                 affected_refs=["table:hive.dw.other"], version=None, declaration_id=None,
                 schema_core_hash="a" * 64, grain_digest="b" * 64)
    view["grain_proofs"]["hive.dw.other"] = other
    assert digests() == original
    manual = dict(other, source="verified_declaration", declaration_id="manual", version=3)
    view["grain_proofs"]["hive.dw.other"] = manual
    assert digests() == original
    sales = dict(manual, table_fqn="hive.dw.sales", affected_refs=[GMV])
    view["grain_proofs"]["hive.dw.sales"] = sales
    assert digests() == original
    for broken in (
        None, [], {}, {k: v for k, v in other.items() if k != "source"},
        dict(other, source="invalid"), dict(other, columns=[]), dict(other, columns=["id"] * 2),
        dict(other, affected_refs=[]), dict(other, affected_refs=[GMV]),
        dict(other, affected_refs=["metric:missing"]), sales,
        dict(other, version=2), dict(other, declaration_id="manual"),
        dict(other, grain_digest=""), dict(other, grain_digest="!"),
        dict(other, grain_digest="digest"), dict(other, schema_core_hash=None),
        dict(other, schema_core_hash="!"), dict(other, schema_core_hash="schema"),
        dict(manual, version=True), dict(manual, version=0), dict(manual, declaration_id=" "),
        dict(manual, grain_digest="!"), dict(manual, schema_core_hash="!"),
        *({k: v for k, v in manual.items() if k != missing}
          for missing in ("declaration_id", "version", "grain_digest", "schema_core_hash")),
    ):
        view["grain_proofs"] = {"hive.dw.other": broken}
        assert digests() == original, broken
    view["evidence"]["dataset:sales"]["payload"] = {"grain": ["order_no"]}
    query, cli = digests()
    assert query != original[0] and cli != original[1]


def deliver_latest(warehouse):
    from test_live_schema_validation import _deliver
    from test_zone_b_publication import pull

    batch = pull(warehouse[0])["batch_id"]
    _deliver(warehouse, batch)
    return batch


def drop_payment_column(warehouse):
    # Replace one column so the three-column fixture stays above the delivery circuit breaker.
    gateway = warehouse[1]
    gateway.tables_rows = [
        dict(row, column_name="replacement") if row["column_name"] == "paid_cny" else row
        for row in gateway.tables_rows
    ]
    return deliver_latest(warehouse)


def test_live_drop_blocks_confirmation_and_restoration_allows_new_validation(warehouse, queries):
    from semantica_agent.core.errors import AppError
    from semantica_agent.modules.query import plans

    client, gateway, factory, _ = warehouse
    ask, calls, _ = queries
    publish(warehouse)
    base, frames = ask("GMV", SELECT)
    _, body = plan(frames)
    state = client.app.state
    with factory() as db:
        saved = db.scalars(select(QueryPlan)).one()
        db.expunge(saved)
    rows = gateway.tables_rows
    drop_payment_column(warehouse)
    with pytest.raises(AppError) as error:
        plans.recheck(state, saved)
    assert error.value.code == "QUERY_TARGET_INVALID"
    with factory() as db, pytest.raises(AppError) as error:
        plans.verify_submission(db, state.settings, saved)
    assert error.value.code == "QUERY_PLAN_STALE"
    assert client.post(base + "/execute-query", json=body).status_code == 409
    args = dict(sql=SELECT, dialect="Presto")
    failed = client.post(base + "/revalidate-sql", json=args)
    assert failed.status_code == 422 and f"{SALES}.paid_cny" in failed.text
    gateway.tables_rows = rows
    restored = deliver_latest(warehouse)
    assert data(client.post(base + "/revalidate-sql", json=args))["valid"]
    with factory() as db:
        fresh = db.get(QueryPlan, saved.slot)
        assert fresh.release_id == saved.release_id
        assert fresh.validation["batch"] == restored != saved.validation["batch"]
        assert fresh.validation["dependency_digest"] != saved.validation["dependency_digest"]
        plans.verify_submission(db, state.settings, fresh)
    assert not calls


def test_cli_table_search_does_not_authorize_physical_execution(warehouse, queries):
    client = warehouse[0]
    _, calls, _ = queries
    disable = publish(warehouse)
    ask = cli_query(client, SALES)
    args = dict(sql=SELECT, dialect="Doris")
    checked = ask("validate_sql", **args)["structuredContent"]
    assert checked["valid"] and "plan_summary" not in checked
    assert checked["request_type"] == "unknown" and "澄清" in checked["reason"]
    assert ask("execute_query", **args)["isError"]
    assert ask("validate_sql", **args, selected_refs=[], physical_check=True)["isError"]
    plain = ask("validate_sql", **args)["structuredContent"]
    assert "plan_summary" not in plain
    assert not ask("search_knowledge", query="GMV")["isError"]
    matched = ask("validate_sql", **args)["structuredContent"]
    assert matched["target_refs"] == [GMV] and "plan_summary" not in matched
    repair = disable()
    result = ask("search_knowledge", query="GMV")
    assert not result["isError"] and not result["structuredContent"]["c_zone_hits"]
    assert ask("validate_sql", **args)["isError"]
    repair()
    assert not ask("search_knowledge", query=SALES)["isError"]
    assert "plan_summary" not in ask("validate_sql", **args)["structuredContent"]
    assert not data(client.get("/api/v1/chat/plans?project_id=proj_dw"))["items"]
    assert ask("execute_query", **args)["isError"] and calls == []


def plan(frames):
    summary = next(f["plan_summary"] for f in frames if f.get("ready_to_execute"))
    assert len(summary["dependency_digest"]) == 64
    return summary, dict(version=summary["version"], sha256=summary["sha256"])


def test_healthy_reference_pending_and_independent_physical_export(warehouse, queries):
    client = warehouse[0]
    ask, calls, run = queries
    disable = publish(warehouse)
    for question, reason in [
        ("查询利润率同比", "待绑定"),
        ("查询利润率", "待绑定"),
        ("查询利润", "待绑定"),
        (SALES, "已有 C 区声明"),
    ]:
        _, frames = ask(question)
        assert reason in str(frames) and "ready_to_execute" not in str(frames) and calls == []
    base, frames = ask("GMV 多少")
    summary, body = plan(frames)
    assert summary["request_type"] == "business_metric" and summary["target_refs"] == [GMV]
    key = data(client.post(base + "/execute-query", json=body))["query_exec_id"]
    assert run(key) == "succeeded" and len(calls) == 1
    row = data(client.get(base + "/queries"))["executions"][0]
    assert row["result"]["preview"] == [{"amount": "40"}]
    repair = disable()
    assert client.post(base + "/execute-query", json=body).status_code == 409
    _, frames = ask("昨天 GMV 多少")
    assert any(f.get("gap_id") for f in frames)
    assert "ready_to_execute" not in str(frames) and len(calls) == 1
    repair()
    question = f"独立物理核查 {SALES} paid_cny"
    for wrong in [
        SELECT.replace(" FROM", " AS GMV FROM"),
        f"SELECT GMV FROM (SELECT SUM(paid_cny) AS GMV FROM {SALES}) t",
        SELECT.replace("SUM(paid_cny)", "order_no"),
    ]:
        _, frames = ask(question, wrong)
        assert (
            "取数已阻断" in str(frames)
            and "ready_to_execute" not in str(frames)
            and len(calls) == 1
        )
    base, frames = ask(question)
    summary, body = plan(frames)
    assert (
        summary["request_type"] == "physical_check"
        and summary["target_refs"] == []
        and summary["result_target"] == "本次会话的个人查询工作区"
        and summary["physical_scope"] == dict(table=SALES, columns=["paid_cny"])
    )
    key = data(client.post(base + "/execute-query", json=body))["query_exec_id"]
    assert run(key) == "succeeded" and len(calls) == 2
    row = data(client.get(base + "/queries"))["executions"][0]
    assert row["request_type"] == "physical_check" and not row["target_names"]
    for fmt in ["json", "csv", "xlsx"]:
        out = client.get(f"/api/v1/chat/queries/{key}/export?format={fmt}")
        assert out.is_success
        if fmt == "json":
            assert out.json() == {"notice": NOTICE, "rows": [{"amount": "40"}]}
        elif fmt == "csv":
            rows = list(csv.reader(StringIO(out.content.decode("utf-8-sig"))))
            assert rows == [[NOTICE], ["amount"], ["40"]]
        else:
            with ZipFile(BytesIO(out.content)) as book:
                sheet = ET.fromstring(book.read("xl/worksheets/sheet1.xml"))
            rows = sheet.findall(".//{*}row")
            assert [(r.attrib["r"], [c.text for c in r.findall(".//{*}t")]) for r in rows] == [
                ("1", [NOTICE]),
                ("2", ["amount"]),
                ("3", ["40"]),
            ]


@pytest.mark.parametrize("questions", [("统计利润率", "查询GMV"), ("查询利润率", "统计GmV")])
def test_pending_meaning_is_visible_but_damaged_evidence_is_withheld(warehouse, queries, questions):
    from test_native_scenarios_pending import RATE

    ask, calls, _ = queries
    disable = publish(warehouse)
    for question, ref, meaning, notice in [
        (questions[0], RATE, "利润除以成交金额", "待绑定"),
        (questions[1], GMV, "汇总符合统计范围的订单支付金额", "缺少可核验证据"),
    ]:
        if ref == GMV:
            disable()
        seen = []
        _, frames = ask(question, explain=seen)
        assert not any("plan_summary" in f for f in frames) and calls == []
        if ref == GMV:
            gap = next(f for f in frames if "gap_id" in f)
            assert notice in gap["reason"] and ref not in gap["reason"]
            assert not seen and meaning not in str(frames)
            continue
        assert not any("gap_id" in f for f in frames)
        assert len(seen) == 1 and not seen[0]["b_zone_tables"]
        hit = next(h for h in seen[0]["c_zone_hits"] if h["entity_ref"] == ref)
        assert meaning in hit["detail"] and notice in seen[0]["notice"]
        assert "business_formula" in hit["detail"] and hit["anchor"] == RATE
        answer = "".join(f.get("delta", "") for f in frames)
        assert "已核对定义" in answer and meaning in answer and notice in answer
        assert any(
            c["ref"] == ref and meaning in c["detail"]
            for f in frames
            for c in f.get("citations", [])
        )
    with warehouse[2]() as db:
        assert db.scalar(select(QueryPlan)) is None and db.scalar(select(Execution)) is None


@pytest.mark.parametrize(
    ("question", "titles"),
    [("查询GMV", ("GMV", "gmv")), ("查询gmvSales", ("GMV", "gmv")), ("查询gMv", ("gMV", "Gmv"))],
)
def test_casefolded_ambiguity_web_and_cli(warehouse, queries, question, titles):
    from native_query_helpers import OTHER, ambiguous

    ask, calls, _ = queries
    ambiguous(warehouse, titles=titles)
    _, frames = ask(question)
    options = frames[-1]["options"]
    assert {(o["key"], o["title"]) for o in options} == {(GMV, titles[0]), (OTHER, titles[1])}
    assert not any("plan_summary" in f for f in frames)
    cli = cli_query(warehouse[0], question)
    result = cli("search_knowledge", query=question, zones=["C"], top_k=1)["structuredContent"]
    (group,) = result["ambiguity_candidates"]
    assert {c["display_name"] for c in group["candidates"]} == set(titles)
    assert cli("validate_sql", sql=SELECT, dialect="Doris")["isError"]
    assert calls == []


def test_ambiguous_metric_cannot_execute_before_choice_or_without_filters(warehouse, queries):
    from native_query_helpers import QUESTION, ambiguous

    client = warehouse[0]
    ask, calls, _ = queries
    ambiguous(warehouse)
    base, frames = ask(QUESTION)
    card = frames[-1]
    assert "ready_to_execute" not in str(frames) and calls == []
    edit = dict(sql=SELECT, dialect="Doris")
    assert client.post(base + "/revalidate-sql", json=edit).status_code == 404
    assert calls == []
    url = base.split("/messages/")[0] + "/clarifications/" + card["clarification_id"]
    events(client.post(url + "/resolve", json=dict(expected_revision=0, selected_option_key=GMV)))
    rejected = events(client.post(url + "/continue", json=dict(expected_revision=1)))
    assert GMV in str(rejected) and "必选筛选" in str(rejected)
    assert "ready_to_execute" not in str(rejected) and calls == []
    with warehouse[2]() as db:
        assert db.scalar(select(QueryPlan)) is None and db.scalar(select(Execution)) is None


def test_dependency_digest_is_recomputed_before_owner_confirmation(warehouse, queries):
    ask, calls, _ = queries
    publish(warehouse)
    base, frames = ask("GMV")
    _, body = plan(frames)
    with warehouse[2].begin() as db:
        slot = db.scalar(select(QueryPlan))
        slot.validation = dict(slot.validation, dependency_digest="0" * 64)
    denied = warehouse[0].post(base + "/execute-query", json=body)
    assert denied.status_code == 409 and calls == []
    with warehouse[2]() as db:
        assert db.scalar(select(Execution)) is None


def test_durable_intent_does_not_freeze_eligibility(warehouse, queries, monkeypatch):
    ask, calls, run = queries
    publish(warehouse)
    base, frames = ask("GMV")
    summary, body = plan(frames)
    key = data(warehouse[0].post(base + "/execute-query", json=body))["query_exec_id"]
    audit = worker.audit

    def withdraw(db, row, stage, outcome):
        audit(db, row, stage, outcome)
        if stage == "submit":
            damage_evidence(db, summary["release_id"], GMV)

    monkeypatch.setattr(worker, "audit", withdraw)
    assert run(key) == "failed" and calls == []
    with warehouse[2]() as db:
        assert db.get(Execution, key).status == "failed"


@pytest.mark.parametrize("change", ["batch", "double", "digest", "empty", "upstream"])
def test_disabled_or_changed_target_stops_queued_execution_and_replay(
    warehouse, queries, change
):
    client, _, factory, _ = warehouse
    ask, calls, run = queries
    upstream = change == "upstream"
    disable = publish(warehouse, derived() if upstream else None)
    sql = (
        SELECT.replace(
            "SUM(paid_cny)", "ROUND((SUM(paid_cny)-SUM(cost_cny))/NULLIF(SUM(paid_cny),0),2)*100"
        )
        if upstream
        else SELECT
    )
    base, frames = ask(TOTAL if upstream else "GMV", sql)
    summary, body = plan(frames)
    key = data(client.post(base + "/execute-query", json=body))["query_exec_id"]
    if change in {"digest", "empty"}:
        with factory.begin() as db:
            p = db.scalar(select(QueryPlan))
            if change == "digest":
                p.validation = dict(p.validation, dependency_digest="0" * 64)
            else:
                p.selected_refs = []
    elif change == "upstream":
        disable(ref="metric:air__profit")
    elif change == "double":
        drop_payment_column(warehouse)
    else:
        deliver_latest(warehouse)
    assert client.post(base + "/execute-query", json=body).status_code == 409
    assert run(key) == "failed" and calls == []
    assert client.post(base + "/execute-query", json=body).status_code == 409
    if change != "digest":
        edit = client.post(base + "/revalidate-sql", json=dict(sql=SELECT, dialect="Presto"))
        if change == "batch":
            assert data(edit)["valid"]
        else:
            assert edit.status_code in (409, 422)
            if change == "double":
                assert f"物理列已不存在于最新数仓快照 · {SALES}.paid_cny" in edit.text
        assert client.post(base + "/execute-query", json=body).status_code == 409
    assert calls == []
