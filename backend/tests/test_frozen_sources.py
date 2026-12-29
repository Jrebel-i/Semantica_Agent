"""Exercise evidence through real S04 delivery and isolated S07 publication."""

import json

import pytest
from test_build_incremental import URL, execute, submit
from test_document_snapshots import kb as kb
from test_document_snapshots import publish_version
from test_zone_b_publication import warehouse as warehouse

from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.distillation.frozen_sources import freeze_sources, load_sources
from semantica_agent.modules.projects.models import Project


def publish(client, pid="proj_kb"):
    state = client.app.state
    url = URL.replace("proj_kb", pid)
    execute(client, submit(client, "full", url))
    release = client.get(url).json()["data"]["current"]["release_id"]
    with create_session_factory(state.engine)() as db:
        user = db.get(Project, pid).created_by
    return dict(
        engine=state.engine,
        settings=state.settings,
        user_id=user,
        project_id=pid,
        release_id=release,
        backend="postgresql",
    )


def test_freeze_rejects_unpublished_and_wrong_backend(kb):
    client, settings = kb
    publish_version(client, settings)
    params = publish(client)
    frozen = freeze_sources(**params)
    assert frozen.get("a_snapshot_ref") and frozen["b_snapshot_ref"] is None
    assert frozen["base_c_commit"] == "empty_tree"
    for change in (
        {"backend": "other"},
        {"release_id": None},
        {"release_id": "missing"},
        {"user_id": "absent"},
        {"project_id": "unrelated"},
    ):
        with pytest.raises(AppError):
            freeze_sources(**(params | change))


def test_only_frozen_text_with_verifiable_lines_and_live_withdrawal(kb):
    from test_document_snapshots import ZONE

    client, settings = kb
    first = publish_version(client, settings)
    params = publish(client)
    frozen = freeze_sources(**params)
    publish_version(client, settings, "新稿")
    publish(client)
    read = dict(
        engine=params["engine"],
        settings=settings,
        user_id=params["user_id"],
        frozen=frozen,
        query="订单",
    )
    page = load_sources(**read)
    assert len(page["items"]) == 1
    row = page["items"][0]
    assert "初版" in row["text"] and "新稿" not in row["text"]
    anchor = row["anchor"]
    assert anchor["version_id"] == first["version_id"] and anchor["doc_id"] == first["doc_id"]
    assert anchor["start_line"] <= 2 <= anchor["end_line"]
    assert row["path"].endswith("orders.md") and row["parser_version"]
    assert load_sources(**read, max_bytes=128) == {"items": [], "next_offset": 0}
    for change in (
        {"zone": "B"},
        {"frozen": frozen | {"base_c_commit": "altered"}},
        {"user_id": "absent"},
    ):
        with pytest.raises(AppError):
            load_sources(**(read | change))
    doc = ZONE + "/documents/" + first["doc_id"]
    assert client.patch(doc + "/flags", json={"is_deprecated": True}).is_success
    assert not load_sources(**read)["items"]


def test_warehouse_reads_only_published_symbols_and_b1(warehouse):
    from test_build_sources import prepare_warehouse

    batch = prepare_warehouse(warehouse)
    params = publish(warehouse[0], "proj_dw")
    frozen = freeze_sources(**params)
    assert frozen["b_snapshot_ref"] == batch["batch_id"]
    read = dict(
        engine=params["engine"],
        settings=params["settings"],
        user_id=params["user_id"],
        frozen=frozen,
    )
    table = load_sources(**read, query="dwd_air_order_issue_di", zone="B")
    assert len(table["items"]) == 1
    row = table["items"][0]
    assert row["table_fqn"] == "hive.air_dw.dwd_air_order_issue_di"
    assert "ticket_no" in row["columns"]
    symbol = load_sources(**read, query="metric:air__net_sales_amt", zone="C")
    assert any(
        r["ref"] == "metric:air__net_sales_amt"
        and r["path"] == "semantic_models/air.semantic_model.yaml"
        for r in symbol["items"]
    )
    bounded = load_sources(**read, query="metric:air__net_sales_amt", zone="C", max_bytes=2000)
    assert bounded == symbol
    assert len(json.dumps(bounded, ensure_ascii=False).encode()) <= 2000
    metric = bounded["items"][0]
    assert "text" not in metric
    text = json.dumps(metric["payload"], ensure_ascii=False, sort_keys=True)
    assert text[:400] == metric["anchor"]["excerpt"]
    assert len(text) > 400
    blocked = load_sources(**read, query="metric:air__net_sales_amt", zone="C", max_bytes=512)
    assert not blocked["items"] and blocked["next_offset"] is not None
    join = "join:air__ticket_terminal"
    assert any(r["ref"] == join for r in load_sources(**read, query=join, zone="C")["items"])


def test_cursor_survives_withdrawal_and_missing_original_fails_closed(kb):
    from test_document_snapshots import ZONE, confirm, stage

    client, settings = kb
    publish_version(client, settings)
    confirm(client, settings, stage(client, "其他来源", filename="second.md"))
    params = publish(client)
    read = dict(
        engine=params["engine"],
        settings=settings,
        user_id=params["user_id"],
        frozen=freeze_sources(**params),
        query="有效订单",
        limit=1,
    )
    page = load_sources(**read)
    first = page["items"][0]
    assert first["mentions"][0]["business_domain"] == "机票"
    assert page["next_offset"] is not None
    doc = ZONE + "/documents/" + first["anchor"]["doc_id"]
    assert client.patch(doc + "/flags", json={"is_deprecated": True}).is_success
    more = load_sources(**read, offset=page["next_offset"])
    assert len(more["items"]) == 1
    assert more["items"][0]["anchor"]["doc_id"] != first["anchor"]["doc_id"]
    assert more["next_offset"] is None
    root = settings.resolved_zone_a_snapshot_root
    root.rename(root.with_name("offline"))
    with pytest.raises(AppError):
        load_sources(**read)


def test_long_line_tail_is_never_independent_evidence(kb):
    client, settings = kb
    prefix = "有效订单需已出票且非测试单。"
    denial = "以下说法错误："
    claim = "退款单也算有效订单。"
    text = "甲" * (1500 - len(prefix + denial)) + denial + claim
    publish_version(client, settings, text)
    params = publish(client)
    read = dict(
        engine=params["engine"],
        settings=settings,
        user_id=params["user_id"],
        frozen=freeze_sources(**params),
        zone="A",
    )
    page = load_sources(**read, query="退款单")
    (entry,) = page["items"]
    assert entry["text"] == prefix + text
    assert entry["anchor"]["start_line"] == entry["anchor"]["end_line"] == 2
    whole = load_sources(**read, query="有效订单", limit=1)
    assert whole == page
    blocked = load_sources(**read, query="退款单", max_bytes=2048)
    assert not blocked["items"] and blocked["next_offset"] is not None
    assert load_sources(**read, query="退款单", offset=blocked["next_offset"]) == page
