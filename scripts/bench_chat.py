"""From backend/ run PYTHONPATH=src:tests python -m pytest -qs ../scripts/bench_chat.py.

SEMANTICA_TEST_PG_BIN enables disposable Postgres with pgvector. The model and Pod
are local test doubles. The long Latin token is a stress case, not typical prose.
Catalog sizes include the selected model, with a fresh capability record per entry.
"""

import io
import os
from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
import test_pg_store as store
from bench_common import measure
from native_air import reviewed
from semantica_agent.modules.builds import indexes
from semantica_agent.modules.builds.models import CurrentRelease
from semantica_agent.modules.builds.pg_store import write_candidate
from semantica_agent.modules.chat.analyze_result import analyze
from semantica_agent.modules.chat.attachments import MAX_FILE, validated
from semantica_agent.modules.chat.sandbox import _frames
from semantica_agent.modules.operations.models import (
    ModelCapabilitySnapshot,
    PlatformModelConfig,
)
from sqlalchemy.orm import Session
from test_agent_runners_and_probes import (
    DIGEST_PI_V1,
    TEST_KEK,
    FakeRunnerVerifier,
    runner_catalog,
)
from test_analyze_result import message
from test_build_sources import compile_project
from test_chat_runs import API, BODY, KB, Pi, data, events
from test_chat_sandbox import REQ
from test_personal_model_pool import RUNNERS, SYNC, PersonalGateway, bind
from test_zone_c_git_commit import _air_docs

sandbox_pg = store.sandbox_pg
stores = store.stores

# Bars mark runner frame boundaries for the AndroidNativeClient fixture in tests/air.
ANDROID_ANSWER = (
    "按当前口径，|“安卓端”|只统计|安卓原生客户端|产生的交易。|具体可以|分成以下|3 种情况。\n\n|"
    "1. 通过|安卓原生应用|完成交易，|计入安卓端。\n|"
    "2. 在安卓手机上|使用浏览器|完成交易，|不计入。\n|"
    "3. 使用|其他操作系统|的客户端|完成交易，|同样不计入。|\n\n|例如，|有 3 笔交易，|"
    "分别来自|这 3 个渠道，|其中只有|第 1 笔|计入安卓端。|\n\n|依据为|《安卓端》概念定义。"
)


def test_stream_and_attachments():
    parts = [{"text": "订单口径。"}] * 8000
    measure(
        "chat/rpc/8000",
        lambda: "".join(f["text"] for f in _frames(iter(parts), REQ, False)),
    )
    for name, line in (("utf8", "订单,备注\n"), ("ascii", "order_id,note\n")):
        document = line.encode() * 18000
        assert len(document) == 252000 <= MAX_FILE
        measure(
            f"chat/attachment/csv/{name}",
            lambda b=document: validated("orders.csv", b)[1],
        )


def test_analysis(tmp_path):
    size = 131072
    for name, table in [
        ("integer", pa.table({"id": range(size)})),
        ("decimal", pa.table({"amount": [Decimal("1234.56"), None] * (size // 2)})),
        ("text", pa.table({"text": ["1234.56", "7"] * (size // 2)})),
        ("text-unique", pa.table({"text": [str(i) for i in range(size)]})),
    ]:
        buffer = io.BytesIO()
        pq.write_table(table, buffer, row_group_size=2048)
        stream = message(buffer.getvalue(), size)
        measure(
            f"chat/parquet/{name}/{size}",
            lambda b=stream: analyze(b, tmp_path),
            prepare=lambda b=stream: b.seek(0),
        )


@pytest.mark.skipif(not os.getenv("SEMANTICA_TEST_PG_BIN"), reason="needs disposable PostgreSQL")
def test_web_turn(stores, sandbox_pg, monkeypatch, tmp_path):
    pid, _, reader, builder = stores
    client = sandbox_pg[0]
    state = client.app.state
    monkeypatch.setattr(state.settings, "zone_c_git_root", tmp_path / "git")
    monkeypatch.setattr(state.settings, "credential_master_keys", TEST_KEK)
    monkeypatch.setattr(state.settings, "credential_active_key_version", "v1")
    monkeypatch.setattr(
        indexes, "open_embedder", lambda *args: lambda texts: [[1, 0] for _ in texts]
    )
    state.settings.chat_sandbox = runner_catalog()
    state.agent_runner_verifier = FakeRunnerVerifier()
    state.personal_model_gateway = PersonalGateway()
    data(client.get(RUNNERS))
    data(client.post(RUNNERS + "/pi/verify", json={"candidate_image_digest": DIGEST_PI_V1}))
    bind(client)
    data(client.post(SYNC))
    source = "ontology/air.ontology.yaml"
    reviewed(client, pid, {source: _air_docs()[source]})
    version = store._build(stores, overlay=compile_project(client, pid))
    write_candidate(builder, *version, lambda texts: [[1, 0] for _ in texts])
    store._publish(stores, *version)
    with Session(reader) as db, db.begin():
        db.merge(CurrentRelease(project_id=pid, release_id=version[1]))
    state.chat_sandbox = Pi()
    path = API + "/" + data(client.post(API, json=dict(KB, project_id=pid)))["session_id"]
    scope = {"project_id": pid}

    def answer(req):
        yield {"type": "ready"}
        hits = yield {"type": "search"}
        assert hits["c_zone_hits"]
        for part in chunks:
            yield {"type": "text", "text": part}
        yield {"type": "completed"}

    def send():
        body = dict(BODY, content="安卓端口径是什么？", client_request_id=uuid4().hex)
        return client.post(path + "/messages", params=scope, json=body)

    recorded = []

    def record(response):
        frames = events(response)
        deltas = [f["delta"] for f in frames if "delta" in f]
        assert "run.completed" in response.text and deltas == chunks
        assert [f["seq"] for f in frames] == list(range(1, len(frames) + 1))
        recorded.append(frames)
        return deltas

    state.chat_sandbox.stream = answer
    streamed = ANDROID_ANSWER.split("|")
    assert len(streamed) == 32
    for name, chunks in (
        ("8", ["安卓原生客户端。"]),
        ("stream/32", streamed),
        ("65536", ["A" * 65535 + "。"]),
    ):
        if name != "stream/32":
            assert len(chunks) == 1 and len(chunks[0]) == int(name)
        measure(f"chat/post-sse/{name}", send, result=record)

    def history(response):
        session = data(response)
        assert session["project_id"] == pid
        rows = session["runs"]
        assert all(r["status"] == "completed" for r in rows)
        assert [[e["data"] for e in r["events"]] for r in rows] == recorded
        return [[f["delta"] for f in group if "delta" in f] for group in recorded]

    measure("chat/http/history", lambda: client.get(path, params=scope), result=history)
    replay = path + "/runs/" + recorded[-1][0]["run_id"] + "/events"

    def replayed(response):
        frames = events(response)
        assert frames == recorded[-1][3:]
        return frames[-2]["delta"]

    measure(
        "chat/sse/replay",
        lambda: client.get(replay, params=dict(scope, after=3)),
        result=replayed,
    )
    _create_sessions(client, sandbox_pg[1], pid)


def _create_sessions(client, admin, pid):
    """Keep the selected pi model fixed while its catalog and probe history grow."""
    ids = client.app.state.personal_model_gateway.ids
    payload = dict(KB, project_id=pid, thinking_level="low")

    def check(response):
        row = data(response)
        assert payload.items() <= row.items()
        assert row["session_id"] and row["updated_at"]
        return {k: v for k, v in row.items() if k not in {"session_id", "project_id", "updated_at"}}

    inserted = 0
    for count in (3, 1000, 8000):
        ids.extend(f"model-{i}" for i in range(len(ids), count))
        now = datetime.now(UTC)
        with Session(admin) as db, db.begin():
            cfg = db.get(PlatformModelConfig, "default")
            snapshot = {
                "gateway_base_url": cfg.base_url,
                "gateway_config_version": cfg.version,
                "vision_status": "supported",
                "thinking_status": "supported",
                "thinking_levels_json": '["low"]',
                "probe_status": "ok",
                "probed_at": now,
                "created_at": now,
                "updated_at": now,
            }
            for start in range(inserted, count, 500):
                db.execute(
                    ModelCapabilitySnapshot.__table__.insert(),
                    [
                        dict(snapshot, snapshot_id=f"cap_{i}", model_id=ids[i])
                        for i in range(start, min(start + 500, count))
                    ],
                )
        inserted = count
        pool = data(client.post(SYNC))
        pi = next(r for r in pool["runners"] if r["agent_id"] == "pi")
        assert len(pi["models"]) == count
        measure(
            f"chat/http/create-session/catalog-and-probes/{count}",
            lambda: client.post(API, json=payload),
            result=check,
        )
