"""Regression coverage for Zone A uploads, migration pages and infra endpoints."""

import asyncio
import json
import tempfile
import threading
from datetime import timedelta
from io import BytesIO
from types import SimpleNamespace

import anyio
import pytest
import starlette.formparsers as starlette_formparsers
from fastapi import Request
from fastapi.testclient import TestClient
from identity_helpers import seed_user_headers
from sqlalchemy import event, select, update
from starlette.datastructures import UploadFile
from test_document_snapshots import ZONE
from test_document_snapshots import kb as kb
from test_operations_admin import INFRA_SECRET_VAL, TEST_KEK, FakeInfraHealthChecker
from test_zone_c_git_commit import _bootstrap_admin_headers

from semantica_agent.app import create_app
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.documents import router, usecases
from semantica_agent.modules.documents.models import ZoneAMigrationCall, ZoneAMigrationTask
from semantica_agent.modules.iam.models import AuthAuditLog
from semantica_agent.modules.operations.models import InfraService

LIMIT = 128 * 1024


class RecordedUpload(UploadFile):
    def __init__(self, size, *, filename="orders.md", fail_after=None):
        super().__init__(BytesIO(b"a" * size), filename=filename)
        self.read_sizes = []
        self.consumed = 0
        self.fail_after = fail_after

    async def read(self, size=-1):
        self.read_sizes.append(size)
        if self.fail_after is not None and len(self.read_sizes) > self.fail_after:
            raise OSError("simulated broken upload stream")
        data = await super().read(size)
        self.consumed += len(data)
        return data


@pytest.fixture
def upload(monkeypatch):
    state = SimpleNamespace(engine=None, settings=SimpleNamespace(zone_a_max_upload_bytes=LIMIT))
    request = Request({"type": "http", "app": SimpleNamespace(state=state), "headers": []})
    calls = []
    auth_threads = []

    def fake_identity(req):
        auth_threads.append(threading.get_ident())
        return {"actor": SimpleNamespace(user=SimpleNamespace(user_id="u1")), "request_id": "r1"}

    def process(engine, settings, project_id, files, **kwargs):
        calls.append((threading.get_ident(), files))
        return {}

    monkeypatch.setattr(router, "request_identity", fake_identity)
    monkeypatch.setattr(router, "require_permission", lambda *a, **kw: {"knowledge:assets"})
    monkeypatch.setattr(router, "upload_zone_a_documents", process)
    return request, calls, auth_threads


def test_upload_at_limit_reads_chunks_and_runs_auth_and_work_on_worker(upload):
    request, calls, auth_threads = upload
    file = RecordedUpload(LIMIT)
    asyncio.run(router.post_knowledge_zone_a_documents(request, "proj_kb", [file]))
    main_thread = threading.get_ident()
    thread, files = calls[0]
    assert auth_threads and auth_threads[0] != main_thread
    assert thread != main_thread
    assert files == [("orders.md", b"a" * LIMIT)]
    assert len(file.read_sizes) >= 3 and all(0 < n <= 65536 for n in file.read_sizes)
    assert file.file.closed


def test_multi_file_upload_exceeding_single_file_limit_still_succeeds(upload):
    request, calls, _ = upload
    # 2 files at 75% of single-file limit (1.5x single-file limit total) stay within batch budget.
    size = (LIMIT * 3) // 4
    files = [RecordedUpload(size, filename=f"doc{i}.md") for i in range(2)]
    asyncio.run(router.post_knowledge_zone_a_documents(request, "proj_kb", files))
    assert len(calls) == 1
    assert [len(raw) for _, raw in calls[0][1]] == [size, size]
    assert all(f.file.closed for f in files)


def test_single_oversized_file_stops_at_first_excess_byte_and_preserves_batch_feedback(
    kb, monkeypatch
):
    client, settings = kb
    small_limit = 1024
    monkeypatch.setattr(settings, "zone_a_max_upload_bytes", small_limit)
    read, close = UploadFile.read, UploadFile.close
    consumed: dict[str, int] = {}
    closed: set[str] = set()

    async def record_read(file, size=-1):
        data = await read(file, size)
        consumed[file.filename] = consumed.get(file.filename, 0) + len(data)
        return data

    async def record_close(file):
        await close(file)
        closed.add(file.filename)

    monkeypatch.setattr(UploadFile, "read", record_read)
    monkeypatch.setattr(UploadFile, "close", record_close)
    # Total batch size (600 + 3000 + 600 = 4200B) is within the 10 KiB batch budget while
    # huge.md exceeds the 1 KiB single-file limit and stops reading at byte 1025.
    response = client.post(
        ZONE + "/documents",
        files=[
            ("files", ("good1.md", b"# valid one\n" + b"x" * 600)),
            ("files", ("huge.md", b"# huge\n" + b"y" * 3_000)),
            ("files", ("good2.md", b"# valid two\n" + b"z" * 600)),
        ],
    )
    assert response.status_code == 200, response.text
    payload = response.json()["data"]
    assert (payload["accepted_count"], payload["failed_count"]) == (2, 1)
    by_name = {item["filename"]: item for item in payload["items"]}
    assert by_name["good1.md"]["outcome"] == "accepted"
    assert by_name["good2.md"]["outcome"] == "accepted"
    assert by_name["huge.md"]["outcome"] == "failed"
    assert by_name["huge.md"]["error_code"] == "DOC_TOO_LARGE"
    assert consumed["huge.md"] == small_limit + 1
    assert closed == {"good1.md", "huge.md", "good2.md"}

    # Declared batch size exceeding batch budget (8 * 1500B > 10 KiB) fails fast with HTTP 413
    # without reading file payloads.
    consumed.clear()
    over_batch = client.post(
        ZONE + "/documents",
        files=[("files", (f"big{i}.md", b"y" * 1_500)) for i in range(8)],
    )
    assert over_batch.status_code == 413
    assert over_batch.json()["code"] == "DOC_TOO_LARGE"
    assert not consumed

    # Real ASGI helper supporting multi-chunk streaming, JSON body capture, and spool tracking.
    app = client.app

    async def probe_asgi(headers: list[tuple[bytes, bytes]], chunks: list[bytes]):
        reads = 0
        statuses: list[int] = []
        body_parts: list[bytes] = []
        chunk_iter = iter(chunks)

        async def receive():
            nonlocal reads
            reads += 1
            try:
                chunk = next(chunk_iter)
                return {"type": "http.request", "body": chunk, "more_body": reads < len(chunks)}
            except StopIteration:
                return {"type": "http.request", "body": b"", "more_body": False}

        async def send(msg):
            if msg["type"] == "http.response.start":
                statuses.append(msg["status"])
            elif msg["type"] == "http.response.body":
                body_parts.append(msg.get("body", b""))

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": ZONE + "/documents",
            "raw_path": (ZONE + "/documents").encode(),
            "query_string": b"",
            "headers": headers,
            "client": ("127.0.0.1", 12345),
            "server": ("testserver", 80),
        }
        await app(scope, receive, send)
        raw_body = b"".join(body_parts)
        return statuses[0], json.loads(raw_body) if raw_body else {}, reads

    # Unauthenticated HTTP upload fails with 401 before ASGI receive() is ever called.
    unauth_status, _, unauth_reads = asyncio.run(
        probe_asgi(
            [(b"content-type", b"multipart/form-data; boundary=b"), (b"content-length", b"20000")],
            [b"x" * 20_000],
        )
    )
    assert (unauth_status, unauth_reads) == (401, 0)

    # Authenticated user without knowledge:assets fails with 403 before ASGI receive() is called.
    no_perm_headers = seed_user_headers(
        settings, user_id="usr_no_upload_perm", username="no_upload_perm"
    )
    forbid_status, forbid_json, forbid_reads = asyncio.run(
        probe_asgi(
            [
                (b"authorization", no_perm_headers["Authorization"].encode()),
                (b"content-type", b"multipart/form-data; boundary=b"),
                (b"content-length", b"20000"),
            ],
            [b"x" * 20_000],
        )
    )
    assert (forbid_status, forbid_json["code"], forbid_reads) == (403, "IAM_PERMISSION_DENIED", 0)

    # Track spooled temp files and exact bytes written to multipart temp files during parsing.
    spooled_files: list[tempfile.SpooledTemporaryFile] = []
    spooled_bytes = 0
    orig_spooled = starlette_formparsers.SpooledTemporaryFile

    class TrackedSpooledFile(orig_spooled):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            spooled_files.append(self)

        def write(self, s):
            nonlocal spooled_bytes
            spooled_bytes += len(s)
            return super().write(s)

    monkeypatch.setattr(starlette_formparsers, "SpooledTemporaryFile", TrackedSpooledFile)

    def multipart_chunks(file_count: int, file_size: int, chunk_size: int) -> list[bytes]:
        hdr = '--b\r\nContent-Disposition: form-data; name="files"; filename="f{}.md"\r\n\r\n'
        parts = [hdr.format(i).encode() + (b"x" * file_size) + b"\r\n" for i in range(file_count)]
        parts.append(b"--b--\r\n")
        payload = b"".join(parts)
        return [payload[i : i + chunk_size] for i in range(0, len(payload), chunk_size)]

    # Multi-chunk streaming (no Content-Length) exceeding batch file budget (11 * 1024 B > 10 KiB,
    # even though total wire bytes < max_body) aborts mid-stream without reading trailing chunks,
    # never spools more than max_request file bytes, and closes every opened temp file.
    auth_header = client.headers["authorization"].encode()
    small_chunks = multipart_chunks(12, small_limit, 512)
    chunked_status, chunked_json, chunked_reads = asyncio.run(
        probe_asgi(
            [
                (b"authorization", auth_header),
                (b"content-type", b"multipart/form-data; boundary=b"),
            ],
            small_chunks,
        )
    )
    assert (chunked_status, chunked_json["code"]) == (413, "DOC_TOO_LARGE")
    assert 0 < chunked_reads < len(small_chunks)
    assert spooled_bytes <= small_limit * 10
    assert spooled_files and all(f.closed for f in spooled_files)

    # Max single-file config (100 MiB) enforces 100 MiB absolute ceiling on both Content-Length
    # pre-check (0 receive calls) and chunked 101 x 1 MiB multipart streaming (<= 100 MiB spooled).
    monkeypatch.setattr(settings, "zone_a_max_upload_bytes", 100 * 1024 * 1024)
    huge_cl_status, huge_cl_json, huge_cl_reads = asyncio.run(
        probe_asgi(
            [
                (b"authorization", auth_header),
                (b"content-type", b"multipart/form-data; boundary=b"),
                (b"content-length", str(101 * 1024 * 1024).encode()),
            ],
            [b""],
        )
    )
    assert (huge_cl_status, huge_cl_json["code"], huge_cl_reads) == (413, "DOC_TOO_LARGE", 0)

    spooled_files.clear()
    spooled_bytes = 0
    one_mib = 1024 * 1024
    # Build 102 x 1 MiB chunks on demand via part chunks so trailing chunks are proven unread.
    big_part_body = b"z" * one_mib
    big_hdr = '--b\r\nContent-Disposition: form-data; name="files"; filename="m{}.md"\r\n\r\n'
    big_chunks = [big_hdr.format(i).encode() + big_part_body + b"\r\n" for i in range(102)] + [
        b"--b--\r\n"
    ]
    big_status, big_json, big_reads = asyncio.run(
        probe_asgi(
            [
                (b"authorization", auth_header),
                (b"content-type", b"multipart/form-data; boundary=b"),
            ],
            big_chunks,
        )
    )
    assert (big_status, big_json["code"]) == (413, "DOC_TOO_LARGE")
    assert big_reads < len(big_chunks)
    assert spooled_bytes <= 100 * one_mib
    assert spooled_files and all(f.closed for f in spooled_files)


def test_request_batch_budget_aborts_early_and_closes_unread_files(upload):
    request, calls, _ = upload
    # Batch budget is LIMIT * 10; 11 files of size LIMIT exceed it at byte LIMIT*10 + 1.
    files = [RecordedUpload(LIMIT, filename=f"f{i}.md") for i in range(12)]
    with pytest.raises(AppError) as error:
        asyncio.run(router.post_knowledge_zone_a_documents(request, "proj_kb", files))
    assert (error.value.status_code, error.value.code) == (413, "DOC_TOO_LARGE")
    assert sum(f.consumed for f in files) == LIMIT * 10 + 1
    assert not files[-1].read_sizes and not calls
    assert all(f.file.closed for f in files)


def test_unauthorized_upload_reads_zero_bytes_and_closes_all_files(upload, monkeypatch):
    request, calls, _ = upload

    def deny(*args, **kwargs):
        raise AppError.forbidden("IAM_PERMISSION_DENIED", "forbidden")

    monkeypatch.setattr(router, "require_permission", deny)
    files = [RecordedUpload(LIMIT * 2, filename="big.md"), RecordedUpload(10, filename="small.md")]
    with pytest.raises(AppError) as error:
        asyncio.run(router.post_knowledge_zone_a_documents(request, "proj_kb", files))
    assert (error.value.status_code, error.value.code) == (403, "IAM_PERMISSION_DENIED")
    assert all(f.consumed == 0 and not f.read_sizes and f.file.closed for f in files)
    assert not calls


def test_mid_read_error_and_anyio_cancel_still_close_all_files(upload):
    request, calls, _ = upload
    broken = [RecordedUpload(LIMIT, fail_after=1), RecordedUpload(10)]
    with pytest.raises(OSError):
        asyncio.run(router.post_knowledge_zone_a_documents(request, "proj_kb", broken))
    assert all(f.file.closed for f in broken) and not calls

    async def run_cancelled():
        class CancellingUpload(UploadFile):
            def __init__(self, scope):
                spooled = tempfile.SpooledTemporaryFile(max_size=1)
                spooled.write(b"abc")
                spooled.rollover()
                spooled.seek(0)
                super().__init__(spooled, filename="c.md")
                self._scope = scope

            async def read(self, size=-1):
                self._scope.cancel()
                await anyio.sleep(0)
                return b""

        with anyio.CancelScope() as scope:
            cancel_files = [CancellingUpload(scope), CancellingUpload(scope)]
            assert all(not f._in_memory for f in cancel_files)
            await router.post_knowledge_zone_a_documents(request, "proj_kb", cancel_files)
        assert scope.cancel_called
        assert all(f.file.closed for f in cancel_files)

    asyncio.run(run_cancelled())


def test_invalid_infra_addresses_and_legacy_healthcheck_return_422(migrated_settings_factory):
    settings, _ = migrated_settings_factory()
    settings = settings.model_copy(
        update={"credential_master_keys": TEST_KEK, "credential_active_key_version": "v1"}
    )
    app = create_app(settings)
    checker = FakeInfraHealthChecker()
    app.state.infra_health_checker = checker
    path = "/api/v1/admin/infra/services/embedding"
    payload = {
        "params": {"model": "BAAI/bge-m3", "model_version": "v1", "dim": 1024},
        "expected_version": 1,
        "secret_action": "replace",
        "access_secret": INFRA_SECRET_VAL,
    }
    with TestClient(app, raise_server_exceptions=False) as client:
        _, headers = _bootstrap_admin_headers(client, settings)
        for endpoint in (
            "http://[::1",
            "https://[::1]:badport",
            "http://[invalid]",
            "http://[::1]junk",
            "http://[::1%25e[abc]",
            "http://[::1%25if:1]",
            "http://[::1%25abc^]",
            "http://[::1%eth0]",
            "https://host:65536",
            "http://host:",
            "http://host:0",
            "http://bad host",
            "http://bad..host",
            "http://999.0.0.1",
            "http://host\nname",
            "http://[v1.invalid]",
            "http:///path",
            "ftp://host",
        ):
            response = client.put(path, headers=headers, json={**payload, "endpoint": endpoint})
            assert response.status_code == 422, (endpoint, response.text)
            assert response.json()["code"] == "VALIDATION_ERROR"
        assert not checker.calls

        # Seed default infra rows, then inject a legacy malformed endpoint in DB.
        assert client.get("/api/v1/admin/infra/services", headers=headers).status_code == 200
        with create_session_factory(app.state.engine).begin() as session:
            session.execute(
                update(InfraService)
                .filter_by(service_id="embedding")
                .values(endpoint="http://[::1")
            )
        hc = client.post(path + "/healthcheck", headers=headers)
        assert hc.status_code == 422, hc.text
        assert hc.json()["code"] == "VALIDATION_ERROR"
        assert not checker.calls

        # Legacy whitespace-only endpoint returns unconfigured without invoking probe.
        with create_session_factory(app.state.engine).begin() as session:
            session.execute(
                update(InfraService).filter_by(service_id="embedding").values(endpoint="   ")
            )
        ws_hc = client.post(path + "/healthcheck", headers=headers)
        assert ws_hc.status_code == 200, ws_hc.text
        assert ws_hc.json()["data"]["health_status"] == "unconfigured"
        assert not checker.calls

        for valid_endpoint in (
            "https://[::1]:8443/v1",
            "http://[::ffff:127.0.0.1]:8080/v1",
            "http://[fe80::1%25eth0]:8080/v1",
        ):
            current_ver = client.get("/api/v1/admin/infra/services", headers=headers).json()["data"]
            emb = next(item for item in current_ver["items"] if item["service_id"] == "embedding")
            response = client.put(
                path,
                headers=headers,
                json={
                    **payload,
                    "expected_version": emb["version"],
                    "endpoint": valid_endpoint,
                },
            )
            assert response.status_code == 200, (valid_endpoint, response.text)
            assert response.json()["data"]["endpoint"] == valid_endpoint


def test_overrun_pages_match_single_task_with_one_call_query(kb):
    client, _ = kb
    engine = client.app.state.engine

    statements = []

    def observe(conn, cursor, statement, params, context, many):
        if statement.lstrip().upper().startswith("SELECT"):
            statements.append(statement)

    # Empty migration task page makes zero zone_a_migration_calls queries.
    event.listen(engine, "before_cursor_execute", observe)
    try:
        empty_resp = client.get(ZONE + "/migration-tasks", params={"page_size": 10})
    finally:
        event.remove(engine, "before_cursor_execute", observe)
    assert empty_resp.status_code == 200 and empty_resp.json()["data"]["items"] == []
    assert sum("zone_a_migration_calls" in sql for sql in statements) == 0

    response = client.post(
        ZONE + "/documents",
        files=[("files", (f"orders{i}.md", f"# orders {i}\n")) for i in range(50)],
    )
    assert response.status_code == 200, response.text

    # Pending tasks that need no overrun lookup also make zero zone_a_migration_calls queries.
    statements.clear()
    event.listen(engine, "before_cursor_execute", observe)
    try:
        pending_resp = client.get(ZONE + "/migration-tasks", params={"page_size": 10})
    finally:
        event.remove(engine, "before_cursor_execute", observe)
    assert pending_resp.status_code == 200 and len(pending_resp.json()["data"]["items"]) == 10
    assert sum("zone_a_migration_calls" in sql for sql in statements) == 0

    with create_session_factory(engine)() as session:
        tasks = session.scalars(
            select(ZoneAMigrationTask).order_by(ZoneAMigrationTask.task_id)
        ).all()
        assert len(tasks) == 50
        for i, task in enumerate(tasks):
            task.status = "failed"
            if i == 1:
                # Direct outstanding_call_id already persisted (not active).
                task.error_code = "MODEL_USAGE_OVERRUN"
                task.outstanding_call_id = "direct-call-1"
                continue
            if i == 2:
                # stale_ignored task must not backfill even when unreconciled overrun calls exist.
                task.error_code = "MODEL_USAGE_OVERRUN"
                task.stale_ignored = True
                session.add(
                    ZoneAMigrationCall(
                        call_id="call-stale-ignored",
                        task_id=task.task_id,
                        batch_number=1,
                        stage="generating",
                        model_name="model",
                        request_sha256="a" * 64,
                        state="failed",
                        error_code="MODEL_USAGE_OVERRUN",
                        created_at=task.created_at,
                        updated_at=task.created_at,
                    )
                )
                continue
            if i == 3:
                # Regular failed task must not backfill even when unreconciled overrun calls exist.
                task.error_code = "MIGRATION_FAILED"
                session.add(
                    ZoneAMigrationCall(
                        call_id="call-regular-failed",
                        task_id=task.task_id,
                        batch_number=1,
                        stage="generating",
                        model_name="model",
                        request_sha256="a" * 64,
                        state="failed",
                        error_code="MODEL_USAGE_OVERRUN",
                        created_at=task.created_at,
                        updated_at=task.created_at,
                    )
                )
                continue
            task.error_code = "MODEL_USAGE_OVERRUN"
            for suffix in "zabc":
                call_id = f"call-{i}-{suffix}"
                ts = task.created_at + timedelta(seconds=int(suffix != "z"))
                session.add(
                    ZoneAMigrationCall(
                        call_id=call_id,
                        task_id=task.task_id,
                        batch_number=1,
                        stage="generating",
                        model_name="model",
                        request_sha256="a" * 64,
                        state="failed",
                        error_code=task.error_code,
                        created_at=ts,
                        updated_at=ts,
                    )
                )
                if suffix == "c" or i == 0:
                    legacy = i % 2 == 0
                    session.add(
                        AuthAuditLog(
                            audit_id=call_id,
                            action="zone_a_call_reconciled",
                            outcome="success",
                            project_id=None if legacy else task.project_id,
                            target_id=None if legacy else task.task_id,
                            reason_code=f"{task.project_id}:{task.task_id}:{call_id}"
                            if legacy
                            else call_id,
                            request_id="request",
                            created_at=ts,
                        )
                    )
        session.commit()
        expected = [usecases._serialize_task(task).model_dump(mode="json") for task in tasks]
        assert [item["outstanding_call_id"] for item in expected[:5]] == [
            None,
            "direct-call-1",
            None,
            None,
            "call-4-b",
        ]

    counts = []
    for size in (10, 30, 50):
        statements.clear()
        event.listen(engine, "before_cursor_execute", observe)
        try:
            response = client.get(ZONE + "/migration-tasks", params={"page_size": size})
        finally:
            event.remove(engine, "before_cursor_execute", observe)
        assert response.json()["data"]["items"] == expected[:size]
        counts.append((len(statements), sum("zone_a_migration_calls" in sql for sql in statements)))
    assert counts == [(counts[0][0], 1)] * 3
