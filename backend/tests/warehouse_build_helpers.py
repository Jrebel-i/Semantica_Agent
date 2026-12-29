"""Shared warehouse snapshot and build report fixtures."""

import json
from copy import deepcopy

from sqlalchemy import select
from test_build_sources import compile_project
from test_zone_b_publication import BASE, pull

from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.builds.diff import compare
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.warehouse.models import DtbPullBatch, ZoneBTableSnapshot
from semantica_agent.modules.warehouse.snapshot_store import publish

SALES = "hive.air_dw.dws_air_ticket_sales_1d"
ISSUES = "hive.air_dw.dwd_air_order_issue_di"
REFUND = "metric:air__refund_ticket_cnt"
RATIO = "metric:air__refund_ticket_ratio"
NET = "metric:air__net_sales_amt"


def _next(warehouse, pid="proj_dw"):
    base = BASE.replace("proj_dw", pid)
    client, _, factory, root = warehouse
    key = pull(client, base)["batch_id"]
    with factory() as session:
        row = session.get(DtbPullBatch, key)
        tables = list(
            session.scalars(select(ZoneBTableSnapshot).where(ZoneBTableSnapshot.batch_id == key))
        )
        publish(root, json.loads(row.manifest_json), tables)
    result = client.post(base + "/batches/" + key + "/confirm-import")
    assert result.is_success, result.text
    return compile_project(client, pid)


def _report(client, previous, candidate):
    original = deepcopy(candidate)
    with create_session_factory(client.app.state.engine)() as session:
        project = session.get(Project, previous["project_id"])
        report = compare(session, project, previous, candidate)
        assert candidate == original
        assert report == compare(session, project, previous, candidate)
        return report
