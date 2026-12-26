"""S09 static analysis, PostgreSQL confirmation and full-file timings.

Run from backend/ with SEMANTICA_TEST_PG_BIN configured:
PYTHONPATH=src:tests python -m pytest -q -s ../scripts/bench_query.py
Inputs use the same catalog, real approval flow and local DTB double as the tests.
"""

import os
from datetime import date, timedelta
from hashlib import sha256
from io import BytesIO
from types import SimpleNamespace
from zipfile import ZipFile

import pytest
import test_pg_store as store
import test_postgres_projects
import yaml
from bench_common import measure
from native_air import MAPPING, MODEL, ONTOLOGY, air_tree
from semantica_agent.modules.builds import indexes
from semantica_agent.modules.query import execution, result_store
from semantica_agent.modules.query.plans import QueryPlan
from semantica_agent.modules.query.result_stream import publish_spool
from semantica_agent.modules.query.syntax import analyze, parse_readonly
from semantica_agent.modules.warehouse.gateway import PollQueryResult
from sqlalchemy import select
from test_build_sources import compile_project, prepare_warehouse
from test_native_scoped_metrics import extension
from test_query_execution import _confirm, make_card
from test_query_mapping import NET, PERIOD, SALES
from test_query_mapping import check as check_mapping
from test_query_syntax import FACT, PARTITIONS, TABLES

pg_warehouse = store.pg_warehouse


@pytest.fixture
def sandbox_pg(tmp_path_factory, monkeypatch):
    # Each scenario creates proj_dw and requires a fresh private cluster.
    for key in list(os.environ):
        if key.startswith("PG"):
            monkeypatch.delenv(key)
    yield from test_postgres_projects._sandbox(tmp_path_factory)


def test_partition_analysis():
    for count in (1, 30, 365):
        days = [date(2025, 1, 1) + timedelta(days=i) for i in range(count)]
        where = " OR ".join(f"dt = '{day:%Y%m%d}'" for day in days)
        sql = f"SELECT SUM(amount) FROM {FACT} WHERE {where}"
        tree = parse_readonly(sql, "Presto")

        def check(query, where=where, count=count):
            result = analyze(query, TABLES, PARTITIONS)
            assert result.tables == {FACT} and not result.partition_errors
            assert result.pruned == [f"({where})" if count > 1 else where]
            return result.pruned

        measure(f"query_analyze_{count}", lambda tree=tree, check=check: check(tree))
        measure(
            f"query_parse_analyze_{count}",
            lambda sql=sql, check=check: check(parse_readonly(sql, "Presto")),
        )


def test_query_confirmation(pg_warehouse, monkeypatch):
    monkeypatch.setattr(
        indexes, "open_embedder", lambda *args: lambda texts: [[1, 2, 3] for _ in texts]
    )
    card = make_card(pg_warehouse)
    client, base, event, factory = card
    state = client.app.state
    assert state.engine.dialect.name == "postgresql"
    accepted = _confirm(card)
    summary = event["plan_summary"]
    payload = execution.Confirmation(version=summary["version"], sha256=summary["sha256"])
    with factory() as db:
        plan = db.scalars(select(QueryPlan)).one()
        db.expunge(plan)

    def prior():
        with factory() as db:
            result = execution._prior(state.settings, db, plan, payload)
            assert result.query_exec_id == accepted["query_exec_id"]
            return result.status

    def replay():
        response = client.post(base + "/execute-query", json=payload.model_dump())
        assert response.is_success and response.json()["data"] == accepted
        return response.json()["data"]["status"]

    version = "f" * 32
    fresh = payload.model_copy(update={"version": version})
    edited = SimpleNamespace(
        slot=plan.slot,
        user_id=plan.user_id,
        project_id=plan.project_id,
        validation=dict(plan.validation, version=version),
    )

    def new_version():
        with factory() as db:
            assert execution._prior(state.settings, db, edited, fresh) is None
            return "can_submit"

    previous = 0
    for size in (0, 100, 2000):
        with factory.begin() as db:
            active = db.get(execution.Execution, accepted["query_exec_id"])
            for i in range(previous, size):
                version = f"{i:032x}"
                stamp = active.created_at - timedelta(minutes=i + 1)
                db.add(
                    execution.Execution(
                        query_exec_id=version,
                        version=version,
                        slot=active.slot,
                        job_id=f"history-{i}",
                        project_id=active.project_id,
                        user_id=active.user_id,
                        credential_digest=active.credential_digest,
                        status="completed",
                        validation=dict(active.validation, version=version),
                        created_at=stamp,
                        updated_at=stamp,
                    )
                )
        previous = size
        measure(f"query_prior_pg_{size}", prior)
        measure(f"query_confirm_http_{size}", replay)
        with factory.begin() as db:
            db.get(execution.Execution, accepted["query_exec_id"]).status = "completed"
        measure(f"query_new_version_pg_{size}", new_version)
        with factory.begin() as db:
            db.get(execution.Execution, accepted["query_exec_id"]).status = "queued"


def test_query_dimensions(pg_warehouse, monkeypatch):
    """Grow the native test model by 100 bound dimensions before compilation."""
    docs = air_tree()
    sales = docs[MODEL]["datasets"][0]
    metric = extension(sales["metrics"][0])
    columns = [f"region_{i}" for i in range(100)]
    for i, name in enumerate(columns):
        concept, ref = f"Region{i}", f"concept:air__{name}"
        docs[ONTOLOGY]["ontology"].append(
            dict(
                concept=concept,
                type="ValueType",
                extends=["String"],
                description=name,
                annotations=dict(semantica=dict(schema_version=1, ref=ref, display_name=name)),
            )
        )
        field = "sales." + name
        sales["fields"].append(dict(name=name, expression=dict(sql=name)))
        docs[MAPPING]["concept_mappings"].append(
            dict(concept=concept, object_mappings=[dict(expression=field)])
        )
        extension(docs[MAPPING])["bindings"].append(
            dict(ref=f"binding:air__{name}", fields=[field], concept_ref=ref)
        )
        metric["supported_dimensions"].append(ref)
    files = {p: yaml.safe_dump(d, allow_unicode=True) for p, d in docs.items()}
    monkeypatch.setattr("test_build_sources._air_docs", lambda: files)
    prepare_warehouse(pg_warehouse)
    view = compile_project(pg_warehouse[0], "proj_dw")
    for size in (1, 10, 100):
        group = ", ".join(columns[:size])
        query = (
            f"SELECT {group}, ROUND(SUM(net_sales_amt),2) FROM {SALES} "
            f"WHERE {PERIOD} GROUP BY {group}"
        )

        def verify(query=query, size=size):
            used = check_mapping(view, query, NET)
            assert {f"binding:air__{c}" for c in columns[:size]} <= used
            return sorted(used)

        measure(f"query_map_group_{size}", verify)


def test_query_exports(pg_warehouse, monkeypatch):
    monkeypatch.setattr(
        indexes, "open_embedder", lambda *args: lambda texts: [[1, 2, 3] for _ in texts]
    )
    card = make_card(pg_warehouse)
    key = _confirm(card)["query_exec_id"]
    client, _, _, factory = card
    settings = client.app.state.settings
    endpoint = f"/api/v1/chat/queries/{key}/export"
    for count in (25, 20_000, 200_000):
        data = b"code,amount\n" + b"0007,123456789.12\n" * count
        poll = PollQueryResult(
            True, 1, ["code", "amount"], total_count=count, column_types=["STRING", "DECIMAL(12,2)"]
        )
        manifest = publish_spool(settings, key, poll, BytesIO(data))
        with factory.begin() as db:
            row = db.get(execution.Execution, key)
            row.status = "completed"
            row.row_count = count
            row.result_expires_at = row.created_at + timedelta(days=1)
            row.result_manifest = manifest

        def export(fmt):
            response = client.get(endpoint, params=dict(format=fmt))
            assert response.is_success and len(response.content) == int(
                response.headers["Content-Length"]
            )
            digest = sha256(response.content).hexdigest()
            assert response.headers["X-Content-SHA256"] == digest
            if fmt == "xlsx":
                with ZipFile(BytesIO(response.content)) as book:
                    return sha256(book.read("xl/worksheets/sheet1.xml")).hexdigest()
            return digest

        for fmt in ("csv", "json", "xlsx") if count <= 20_000 else ("csv",):
            measure(f"query_export_{fmt}_http_{count}", lambda fmt=fmt: export(fmt))
        result_store.remove(settings, key, manifest)


def test_query_attachment(tmp_path):
    settings = SimpleNamespace(query_result_root=tmp_path)
    key = "a" * 32
    for count in (25, 20_000):
        data = b"code,amount\n" + b"0007,123456789.12\n" * count
        poll = PollQueryResult(
            True,
            1,
            ["code", "amount"],
            total_count=count,
            column_types=["STRING", "DECIMAL(12,2)"],
        )

        def publish(data=data, poll=poll, count=count):
            manifest = publish_spool(settings, key, poll, BytesIO(data))
            result_store.remove(settings, key, manifest)
            assert manifest["rows"] == count and len(manifest["preview"]) == 20
            return {k: v for k, v in manifest.items() if k not in ("token", "csv_format")}

        measure(f"query_publish_csv_{count}", publish)
