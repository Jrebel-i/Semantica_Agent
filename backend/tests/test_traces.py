"""Exercise application lifecycles against a loopback Langfuse OTLP collector."""

import base64
import hashlib
import json
import logging
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
from test_chat_sessions import chat as chat
from test_document_snapshots import kb as kb


@pytest.fixture
def receiver():
    secret = secrets.token_urlsafe() + ":" + secrets.token_urlsafe()
    auth = "Basic " + base64.b64encode(secret.encode()).decode()
    sink = SimpleNamespace(
        secret=secret,
        samples=[],
        status=200,
        hold=False,
        blocked=threading.Event(),
        release=threading.Event(),
        reply=b"{}",
    )

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            obj = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            valid = self.path == "/api/public/otel/v1/traces" and (
                self.headers["Authorization"] == auth
                and self.headers["Content-Type"] == "application/json"
            )
            if not valid:
                self.send_error(401)
                return
            status, reply, hold = sink.status, sink.reply, sink.hold
            for batch in obj["resourceSpans"]:
                for scope in batch["scopeSpans"]:
                    sink.samples.extend(scope["spans"])
            if hold:
                sink.blocked.set()
                sink.release.wait(3)
            self.send_response(status)
            if getattr(sink, "incomplete", False):
                self.send_header("Content-Length", str(len(reply) + 1))
            if status == 307:
                self.send_header("Location", "/redirect")
            self.end_headers()
            self.wfile.write(reply)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    sink.endpoint = f"http://127.0.0.1:{server.server_port}"
    thread = threading.Thread(target=server.serve_forever, args=(0.02,))
    thread.start()
    try:
        yield sink
    finally:
        sink.release.set()
        server.shutdown()
        thread.join()
        server.server_close()


def configure(client, receiver):
    url = "/api/v1/admin/infra/services"
    rows = client.get(url).json()["data"]["items"]
    version = next(r["version"] for r in rows if r["service_id"] == "langfuse")
    result = client.put(
        url + "/langfuse",
        json=dict(
            endpoint=receiver.endpoint,
            expected_version=version,
            access_secret=receiver.secret,
            secret_action="replace",
        ),
    )
    assert result.status_code == 200, result.json()["code"]
    wait_for(
        lambda: any(s["traceId"] == result.headers["X-Langfuse-Trace-Id"] for s in receiver.samples)
    )


def wait_for(predicate):
    until = time.monotonic() + 4
    while time.monotonic() < until:
        if matched := predicate():
            return matched
        time.sleep(0.01)
    pytest.fail("expected telemetry not observed")


def attrs(span):
    return {item["key"]: item["value"]["stringValue"] for item in span["attributes"]}


def test_trace_on_real_request_uses_template_and_redacts_client_correlation(
    kb, receiver, caplog, monkeypatch
):
    client, _ = kb
    configure(client, receiver)
    marker = secrets.token_hex(9)
    # Migration logging config disables existing app loggers in this process.
    monkeypatch.setattr(logging.getLogger("semantica_agent.http"), "disabled", False)
    with caplog.at_level(logging.INFO, logger="semantica_agent.http"):
        response = client.get(
            "/api/v1/unknown/" + marker,
            headers={
                "X-Request-Id": marker,
                "X-Langfuse-Trace-Id": marker,
            },
        )
    assert response.status_code == 404
    key = "req_h_" + hashlib.sha256(marker.encode()).hexdigest()[:32]
    spans = wait_for(
        lambda: [
            s for s in receiver.samples if attrs(s)["langfuse.trace.metadata.request_id"] == key
        ]
    )
    (span,) = spans
    assert span["name"] == "/api/{rest:path}"
    assert span["status"]["code"] == 2
    assert int(span["endTimeUnixNano"]) >= int(span["startTimeUnixNano"])
    assert key in caplog.text
    assert marker not in caplog.text + json.dumps(receiver.samples)
    assert receiver.secret not in caplog.text + json.dumps(receiver.samples)


def grouped(receiver, response):
    trace_id = response.headers["X-Langfuse-Trace-Id"]

    def pair():
        spans = [s for s in receiver.samples if s["traceId"] == trace_id]
        if len(spans) == 2:
            return sorted(spans, key=lambda span: "parentSpanId" in span)

    root, child = wait_for(pair)
    assert root["spanId"] == child["parentSpanId"]
    session = attrs(root)["session.id"]
    assert session == attrs(child)["session.id"]
    assert attrs(child)["langfuse.trace.metadata.request_id"] == response.headers["X-Request-Id"]
    assert attrs(child)["langfuse.observation.type"] == "tool"
    assert int(attrs(child)["langfuse.observation.metadata.duration_ms"]) >= 0
    return root, child


def test_real_mcp_failure_at_http_200_propagates_without_arguments_or_session_token(kb, receiver):
    from test_project_mcp import account, initialize, rpc

    client, _ = kb
    configure(client, receiver)
    headers = initialize(client, account(client)[0])
    marker = secrets.token_hex(13)
    response = rpc(
        client,
        headers,
        "tools/call",
        dict(
            name="validate_sql",
            arguments={
                "sql": "select '" + marker + "'",
                "dialect": "Doris",
            },
        ),
    )
    assert response.status_code == 200 and response.json()["result"]["isError"]
    root, tool = grouped(receiver, response)
    assert tool["name"] == "validate_sql"
    assert root["status"]["code"] == tool["status"]["code"] == 2
    body = json.dumps(receiver.samples)
    for forbidden in (marker, headers["Authorization"], headers["Mcp-Session-Id"]):
        assert forbidden not in body


def test_chat_producer_reports_search_with_original_stream_trace(chat, receiver):
    from test_chat_runs import BODY, events, setup

    client, _, path = setup(chat)
    configure(client, receiver)
    response = client.post(path + "/messages", json=BODY)
    assert events(response) and "event: run.completed" in response.text
    root, search = grouped(receiver, response)
    assert root["status"]["code"] == search["status"]["code"] == 1
    assert search["name"] == "search_knowledge"
    data = json.dumps(receiver.samples, ensure_ascii=False)
    assert BODY["content"] not in data and path.split("/")[-1] not in data


def test_outage_recovers_without_losing_the_independent_audit(kb, receiver):
    from sqlalchemy import select
    from test_project_mcp import account

    from semantica_agent.db.engine import create_session_factory
    from semantica_agent.modules.iam.models import AuthAuditLog

    client, _ = kb
    configure(client, receiver)
    state = client.app.state
    wait_for(lambda: receiver.samples)
    receiver.status = 503
    _, sa = account(client)
    deleted = client.delete("/api/v1/me/service-accounts/" + sa)
    assert deleted.is_success
    wait_for(lambda: state.traces.dropped >= 2)
    with create_session_factory(state.engine)() as db:
        assert db.scalar(
            select(AuthAuditLog.audit_id).where(
                AuthAuditLog.request_id == deleted.headers["X-Request-Id"]
            )
        )
    dropped = state.traces.dropped
    receiver.status = 200
    receiver.reply = b'{"partialSuccess":{"rejectedSpans":"0"}}'
    response = client.get("/api/v1/admin/infra/services")
    trace_id = response.headers["X-Langfuse-Trace-Id"]
    wait_for(lambda: any(item["traceId"] == trace_id for item in receiver.samples))
    state.traces.close()
    assert state.traces.dropped == dropped


def test_queue_is_bounded_while_network_stalls(kb, receiver):
    from concurrent.futures import ThreadPoolExecutor

    from semantica_agent.core.observations import Observation
    from semantica_agent.modules.operations.traces import TraceQueue

    client, _ = kb
    configure(client, receiver)
    receiver.hold = True
    queue = TraceQueue(client.app.state, capacity=4)
    queue.start()

    def submit(index):
        observation = Observation(queue, f"req_{index}")
        observation.finish("/api/v1/admin/infra/services", "ok")

    try:
        submit(0)
        assert receiver.blocked.wait(2)
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(submit, range(1, 101)))
        assert queue.dropped == 96
    finally:
        receiver.release.set()
        queue.close()


def test_deployed_cli_keeps_structured_logs_without_raw_urls(migrated_settings_factory, tmp_path):
    import subprocess
    import sys
    from http.client import HTTPConnection
    from pathlib import Path

    from test_probes_and_version import _unused_tcp_port

    settings, _ = migrated_settings_factory()
    port = _unused_tcp_port()
    marker = secrets.token_hex(16)
    script = """
import semantica_agent.cli as cli
import os
create=cli.create_app
def add_failure(settings):
    app=create(settings)
    @app.get("/test-failure")
    def fail():
        raise RuntimeError(os.environ["EXCEPTION_MARKER"])
    app.router.routes.insert(0,app.router.routes.pop())
    return app
cli.create_app=add_failure
cli.serve_main()
"""
    api = subprocess.Popen(
        [sys.executable, "-B", "-c", script],
        cwd=tmp_path,
        env={
            "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
            "HOME": str(tmp_path),
            "EXCEPTION_MARKER": marker,
            "SEMANTICA_APP_ENV": "test",
            "SEMANTICA_HOST": "127.0.0.1",
            "SEMANTICA_PORT": str(port),
            "SEMANTICA_DATABASE_URL": settings.database_url,
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and api.poll() is None:
            client = HTTPConnection("127.0.0.1", port, timeout=3)
            try:
                client.request("GET", f"/api/v1/private/{marker}?value={marker}")
                response = client.getresponse()
                assert response.status == 404
                response.read()
                client.request("GET", "/test-failure")
                response = client.getresponse()
                assert response.status == 500 and marker.encode() not in response.read()
                break
            except ConnectionRefusedError:
                time.sleep(0.05)
            finally:
                client.close()
        else:
            pytest.fail("local API did not start")
    finally:
        api.terminate()
        output, _ = api.communicate(timeout=10)
    assert marker not in output
    assert "/api/{rest:path}" in output


def test_disabled_exporter_never_recreates_an_unavailable_sqlite_file(migrated_settings_factory):
    from fastapi.testclient import TestClient

    from semantica_agent.app import create_app

    settings, path = migrated_settings_factory()
    with TestClient(create_app(settings)) as client:
        path.rename(path.with_suffix(".offline"))
        response = client.get("/api/v1/nonexistent")
        assert response.status_code == 404
    assert not path.exists()


def test_production_rejects_even_loopback_http_in_probe_and_existing_configuration(kb, receiver):
    from fastapi.testclient import TestClient

    from semantica_agent.app import create_app

    client, settings = kb
    configure(client, receiver)
    app = create_app(settings.model_copy(update={"app_env": "production"}))
    with TestClient(app) as production:
        result = app.state.infra_health_checker.probe_service(
            service_id="langfuse", endpoint=receiver.endpoint, params={}, secret=receiver.secret
        )
        trace_id = production.get("/api/v1/missing").headers["X-Langfuse-Trace-Id"]
    assert not result.ok
    assert app.state.traces.dropped == 1
    assert all(item["traceId"] != trace_id for item in receiver.samples)


def test_stream_recheck_denied_reports_error_after_response_start(chat, receiver, monkeypatch):
    from test_chat_runs import BODY, setup

    from semantica_agent.core.errors import AppError
    from semantica_agent.modules.chat import router

    client, runtime, path = setup(chat)
    configure(client, receiver)
    initial = router._reader
    release = threading.Event()
    reads = 0

    def revoke_after_first_batch(*args):
        nonlocal reads
        reads += 1
        if reads > 1:
            raise AppError(status_code=403, code="ACCESS_REVOKED", message="revoked")
        return initial(*args)

    def delayed_reply(req):
        yield {"type": "ready"}
        yield {"type": "search"}
        release.wait(4)
        yield {"type": "text", "text": "unseen"}
        yield {"type": "completed"}

    runtime.stream = delayed_reply
    monkeypatch.setattr(router, "_reader", revoke_after_first_batch)
    try:
        response = client.post(path + "/messages", json=BODY)
    finally:
        release.set()
    assert response.status_code == 200 and reads == 2 and "unseen" not in response.text
    wait_for(lambda: client.get(path).json()["data"]["runs"][0]["status"] == "completed")
    root, _ = grouped(receiver, response)
    assert root["status"]["code"] == 2


def _queue_receipt():
    # Shape observed from Langfuse 3.227.1. Never retain live receipt contents.
    return dict(
        name="otel-ingestion-job",
        data=dict(
            id="synthetic", timestamp="2026-12-16T00:00:00Z", name="otel-ingestion-job", payload={}
        ),
        opts={},
        id="12",
        progress=0,
        returnvalue=None,
        stacktrace=None,
        priority=0,
        attemptsStarted=0,
        attemptsMade=0,
        stalledCounter=0,
        timestamp=1797391284517,
        queueQualifiedName="bull:otel-ingestion-queue",
    )


def test_v3_queue_receipt_accepts_empty_probe_and_observations(receiver):
    from semantica_agent.modules.operations.traces import export

    receiver.reply = json.dumps(_queue_receipt()).encode()
    assert export(receiver.endpoint, receiver.secret, [], test_mode=True) == 0
    spans = [{"name": "synthetic"}]
    assert export(receiver.endpoint, receiver.secret, spans, test_mode=True) == 0
    assert receiver.samples == spans


@pytest.mark.parametrize(
    "changes",
    [
        {"id": ""},
        {"id": 12},
        {"id": "0"},
        {"id": "1!"},
        {"name": "export"},
        {"queueQualifiedName": "bull:other-queue"},
        {"timestamp": True},
        {"data": {}},
        {"data": {**_queue_receipt()["data"], "name": "other"}},
        {"data": {**_queue_receipt()["data"], "payload": None}},
        {"data": {**_queue_receipt()["data"], "error": "failed"}},
        {"opts": "wrong"},
        {"attemptsMade": 1},
        {"progress": False},
        {"returnvalue": "error"},
        {"stacktrace": ["failed"]},
        {"failedReason": "rejected"},
        {"partialSuccess": {"rejectedSpans": "1"}},
    ],
)
def test_v3_queue_rejects_ambiguous_incomplete_or_failed_jobs(receiver, changes):
    from semantica_agent.modules.operations.traces import export

    receiver.reply = json.dumps(_queue_receipt() | changes).encode()
    with pytest.raises(ValueError):
        export(receiver.endpoint, receiver.secret, [{"name": "synthetic"}], test_mode=True)


def test_v3_queue_only_accepts_complete_bounded_http_200_receipts(receiver):
    from semantica_agent.modules.operations.traces import export

    receiver.reply = json.dumps(_queue_receipt()).encode()
    receiver.status = 500
    with pytest.raises(ValueError):
        export(receiver.endpoint, receiver.secret, [], test_mode=True)
    receiver.status = 200
    receiver.reply = receiver.reply.ljust(8192) + b"{}"
    with pytest.raises(ValueError):
        export(receiver.endpoint, receiver.secret, [], test_mode=True)
    receiver.reply = b'{"partialSuccess":{"rejectedSpans":"1"}}'
    assert export(receiver.endpoint, receiver.secret, [{"name": "synthetic"}], test_mode=True) == 1


def test_short_http_body_cannot_acknowledge_even_valid_json(receiver):
    from semantica_agent.modules.operations.traces import export

    receiver.incomplete = True
    with pytest.raises(ValueError):
        export(receiver.endpoint, receiver.secret, [], test_mode=True)
