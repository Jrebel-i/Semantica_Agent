"""Local Python 3.12 SDK smoke test with no production or backend dependency changes.

Run SEMANTICA_TEST_MCP_SDK=1 uv run --offline pytest tests/test_mcp_sdk.py from
backend with UV_CACHE_DIR pointing at a warm cache if HOME is isolated.
"""

import json
import os
import select
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import pytest
import uvicorn
from test_build_incremental import execute, submit
from test_document_snapshots import confirm, publish_version, stage
from test_document_snapshots import kb as kb
from test_project_mcp import ACCOUNTS, account, default_cli_schemas, tool_schemas
from test_retrieval import search
from test_zone_b_publication import warehouse as warehouse

SDK = "mcp==1.30.0"


def command(home):
    uv = shutil.which("uv")
    if not uv:
        pytest.fail("offline SDK test requires uv")
    cache = subprocess.check_output([uv, "cache", "dir"], text=True).strip()
    env = {"PATH": os.environ["PATH"], "HOME": str(home), "UV_CACHE_DIR": cache}
    run = [uv, "run", "--offline", "--no-project", "--python", sys.executable]
    cmd = [*run, "--with", SDK, "python", "-I"]
    check = subprocess.run(
        [*cmd, "-c", "import mcp"], cwd=home, env=env, capture_output=True, timeout=30
    )
    if check.returncode:
        # Partial wheel caches can lack resolution metadata for already locked backend packages.
        target = home / "sdk"
        fallback = subprocess.run(
            [
                uv,
                "pip",
                "install",
                "--offline",
                "--python",
                sys.executable,
                "--no-deps",
                "--target",
                str(target),
                SDK,
                "httpx-sse==0.4.3",
                "sse-starlette==3.6.0",
                "pyjwt==2.15.1",
            ],
            cwd=home,
            env=env,
            capture_output=True,
            timeout=30,
        )
        if fallback.returncode:
            pytest.fail("warm the local uv cache for the optional MCP 1.30.0 test")
        env["PYTHONPATH"] = str(target)
        cmd = [*run, "python", "-P", "-s"]
    return [*cmd, str(Path(__file__).with_name("mcp_sdk_client.py").resolve())], env


@contextmanager
def loopback(app):
    # TestClient already owns the app lifespan, credentials and migrated temporary database.
    config = uvicorn.Config(app, lifespan="off", log_config=None, access_log=False)
    server = uvicorn.Server(config)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert server.started
            yield port
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            assert not thread.is_alive()


def expected_evidence(client, settings):
    publish_version(client, settings)
    for name in ("补充", "例外"):
        confirm(client, settings, stage(client, name, filename=f"{name}.md"))
    execute(client, submit(client, "full"))
    debug = search(client)
    assert len(debug["hits"]) == 3
    records = []
    for hit in debug["hits"]:
        doc, section, lines = hit["source"].split(" · ")
        key, version = doc.split("@")
        evidence = search(client, release_id=debug["release_id"], evidence_ref=hit["ref"])
        records.append(
            dict(
                doc_id=key,
                anchor=version + ":" + section,
                line_range=lines.replace("–", "-L"),
                snippet=hit["snippet"],
                text=evidence["hits"][0]["evidence"],
            )
        )
    return records


def expect(proc, stage):
    assert select.select([proc.stdout], [], [], 30)[0], stage
    message = proc.stdout.readline(100)
    if message != (stage + "\n").encode():
        if message.startswith(b"failed line ") and message[12:].strip().isdigit():
            pytest.fail(f"SDK failed at line {int(message[12:])} before {stage}")
        pytest.fail(f"SDK failed before {stage}")


@contextmanager
def sdk_process(client, tmp_path, config):
    cmd, env = command(tmp_path)
    with (
        loopback(client.app) as port,
        subprocess.Popen(
            cmd,
            cwd=tmp_path,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
            start_new_session=True,
        ) as proc,
    ):
        try:
            proc.stdin.write((json.dumps(dict(config, port=port)) + "\n").encode())
            yield proc
            expect(proc, "complete")
            assert proc.wait(timeout=15) == 0
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)


@pytest.mark.skipif(os.getenv("SEMANTICA_TEST_MCP_SDK") != "1", reason="opt-in offline MCP SDK")
def test_python_sdk_project_session(kb, tmp_path):
    client, settings = kb
    schemas = default_cli_schemas()
    records = expected_evidence(client, settings)
    calls = []

    class NoWarehouse:
        def __getattr__(self, name):
            calls.append(name)
            raise AssertionError("unexpected warehouse access")

    client.app.state.dtb_gateway_client = NoWarehouse()
    h, sa = account(client)
    with sdk_process(
        client, tmp_path, dict(auth=h["Authorization"], schemas=schemas, records=records)
    ) as proc:
        expect(proc, "rotate")
        publish_version(client, settings, "第二版")
        execute(client, submit(client))
        proc.stdin.write(b"updated\n")
        expect(proc, "revoke")
        assert client.delete(ACCOUNTS + "/" + sa).is_success
        proc.stdin.write(b"revoked\n")
    assert not calls


@pytest.mark.skipif(os.getenv("SEMANTICA_TEST_MCP_SDK") != "1", reason="opt-in offline MCP SDK")
def test_python_sdk_warehouse_session(warehouse, tmp_path, monkeypatch):
    import csv

    import pyarrow.parquet as pq
    from test_chat_sessions import data
    from test_cli_clarifications import ROOT as CARDS
    from test_cli_clarifications import resolve
    from test_cli_execution import PID, confirm
    from test_query_mapping import NET, PERIOD, SALES
    from test_query_sample import KEY, setup

    from semantica_agent.modules.distillation.evolution_models import ProjectEvolutionPolicy
    from semantica_agent.modules.query import worker
    from semantica_agent.modules.warehouse.gateway import PollQueryResult, SubmitQueryResult

    client, gateway, factory, _ = warehouse
    view, key, samples, _ = setup(warehouse)
    data(client.put(KEY, json=dict(dev_key=key)))
    with factory.begin() as db:
        db.merge(
            ProjectEvolutionPolicy(project_id="proj_dw", allow_mcp_knowledge_contributions=True)
        )
    token, sa = account(client, "sdk", "proj_dw", scope="knowledge_and_query", contributions=True)
    config = dict(
        schemas=tool_schemas(),
        auth=token["Authorization"],
        sales=SALES,
        dimension_sql=f"SELECT plating_carrier FROM {SALES} WHERE {PERIOD}",
        sql=(
            f"SELECT plating_carrier, ROUND(SUM(net_sales_amt), 2) AS net FROM {SALES} "
            f"WHERE {PERIOD} GROUP BY plating_carrier"
        ),
        release=view().release_id,
    )
    executions = []
    rows = [dict(plating_carrier=f"test-{i:02d}", net=str(i)) for i in range(24)]

    def submit_query(*, agent_key, sql, data_source, **kwargs):
        assert agent_key == key and data_source == "presto-emr"
        executions.append(sql)
        return SubmitQueryResult(query_key="sdk")

    def poll_query(*, agent_key, query_key):
        assert agent_key == key and query_key == "sdk"
        return PollQueryResult(True, 1, list(rows[0]), rows, len(rows))

    monkeypatch.setattr(worker, "HttpDtbGatewayClient", lambda settings: gateway)
    with sdk_process(client, tmp_path, config) as proc:
        for question in ("dimension", "metric"):
            expect(proc, question)
            (card,) = data(client.get(CARDS + PID))
            assert not card["selected_option_key"]
            chosen = data(resolve(client, "proj_dw", card, "plating_carrier"))
            assert chosen["revision"] == 1 and chosen["selected_option_key"] == "plating_carrier"
            proc.stdin.write(b"selected\n")
        expect(proc, "confirm")
        assert len(samples) == 2 and "LIMIT 5" in samples[1]
        gateway.submit_personal_query = submit_query
        gateway.poll_query_result = poll_query
        plan = confirm(client)
        assert plan["sa_id"] == sa and not executions
        assert plan["plan_summary"]["target_refs"] == [NET]
        proc.stdin.write(b"confirmed\n")
        expect(proc, "revoke")
        assert executions == [plan["sql"]]
        folder = tmp_path / "results"
        (csv_file,) = folder.glob("*.csv")
        with csv_file.open(newline="") as file:
            assert list(csv.DictReader(file)) == rows
        assert pq.read_table(csv_file.with_suffix(".parquet")).to_pylist() == rows
        assert client.delete(ACCOUNTS + "/" + sa).is_success
        proc.stdin.write(b"revoked\n")
