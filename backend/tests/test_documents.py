"""Tests for Zone A multi-format import, dedup, rejection, isolation, and versioned reader."""

import io
import sqlite3
import zipfile
import zlib
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from semantica_agent.app import create_app
from semantica_agent.config import Settings
from semantica_agent.db.engine import create_db_engine, create_session_factory
from semantica_agent.modules.iam.models import AuthSession, IamUser
from semantica_agent.modules.iam.security import hash_password, issue_session_jwt
from semantica_agent.modules.iam.usecases import bootstrap_admin_user


def _build_pdf_bytes(pages: list[list[str]], *, compress: bool = True) -> bytes:
    """Build a valid multi-page PDF with BT/ET text operators and optional FlateDecode streams."""
    objs: list[str] = [
        "1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
    ]
    page_ids: list[int] = []
    next_id = 3
    page_objs: list[str] = []
    for lines in pages:
        page_id = next_id
        content_id = next_id + 1
        next_id += 2
        page_ids.append(page_id)
        page_objs.append(
            f"{page_id} 0 obj\n<< /Type /Page /Parent 2 0 R /Contents {content_id} 0 R >>\nendobj\n"
        )
        bt_cmds = "\n".join(
            "BT /F1 12 Tf ("
            + ln.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
            + ") Tj ET"
            for ln in lines
        ).encode("utf-8")
        if compress:
            payload = zlib.compress(bt_cmds)
            page_objs.append(
                f"{content_id} 0 obj\n<< /Length {len(payload)} /Filter /FlateDecode >>\nstream\n"
                + payload.decode("latin-1")
                + "\nendstream\nendobj\n"
            )
        else:
            page_objs.append(
                f"{content_id} 0 obj\n<< /Length {len(bt_cmds)} >>\nstream\n"
                + bt_cmds.decode("latin-1")
                + "\nendstream\nendobj\n"
            )
    kids = " ".join(f"{pid} 0 R" for pid in page_ids)
    objs.append(f"2 0 obj\n<< /Type /Pages /Kids [{kids}] /Count {len(page_ids)} >>\nendobj\n")
    objs.extend(page_objs)
    return ("%PDF-1.4\n" + "".join(objs) + "%%EOF\n").encode("latin-1")


def _build_scanned_empty_pdf() -> bytes:
    return (
        b"%PDF-1.4\n"
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n"
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /Contents 4 0 R >>\nendobj\n"
        b"4 0 obj\n<< /Length 28 >>\nstream\nq 100 0 0 100 0 0 cm /Im1 Do Q\nendstream\nendobj\n"
        b"%%EOF\n"
    )


def _build_docx_bytes(
    paragraphs: list[tuple[str | None, str]],
    *,
    xxe_inject: bool = False,
    zip_slip: bool = False,
) -> bytes:
    """Build an OOXML .docx archive containing paragraphs, heading styles, and a table."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>',
        )
        p_xml: list[str] = []
        for style, text in paragraphs:
            ppr = f'<w:pPr><w:pStyle w:val="{style}"/></w:pPr>' if style else ""
            p_xml.append(f"<w:p>{ppr}<w:r><w:t>{text}</w:t></w:r></w:p>")
        doc_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            + ('<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>' if xxe_inject else "")
            + '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            + "<w:body>"
            + "".join(p_xml)
            + "</w:body></w:document>"
        )
        zf.writestr("word/document.xml", doc_xml.encode("utf-8"))
        if zip_slip:
            zf.writestr("../../outside.txt", b"escape")
    return buf.getvalue()


def _seed_user_headers(
    settings: Settings,
    *,
    user_id: str,
    username: str,
    role_id: str,
) -> dict[str, str]:
    engine = create_db_engine(settings.database_url)
    now = datetime.now(UTC)
    sid = f"sess_{user_id}"
    try:
        with create_session_factory(engine)() as session:
            session.add(
                IamUser(
                    user_id=user_id,
                    username=username,
                    display_name=username,
                    auth_method="password",
                    status="active",
                    role_id=role_id,
                    password_hash=hash_password("MemberPass!2026"),
                    created_at=now,
                    updated_at=now,
                )
            )
            session.flush()
            session.add(
                AuthSession(
                    session_id=sid,
                    user_id=user_id,
                    auth_method="password",
                    issued_at=now,
                    expires_at=now + timedelta(hours=8),
                )
            )
            session.commit()
    finally:
        engine.dispose()

    tok = issue_session_jwt(
        secret=settings.auth_secret_key,
        user_id=user_id,
        session_id=sid,
        issued_at=now,
        expires_at=now + timedelta(hours=8),
    )
    return {"Authorization": f"Bearer {tok}"}


def test_zone_a_batch_import_formats_dedupe_rejections_and_versioned_reader(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
) -> None:
    settings, db_path = migrated_settings_factory()
    engine = create_db_engine(settings.database_url)
    try:
        admin_res = bootstrap_admin_user(
            engine,
            username="ops-admin",
            password="ValidAdminPass!2026",
            display_name="平台管理员",
        )
    finally:
        engine.dispose()

    ordinary_headers = _seed_user_headers(
        settings, user_id="usr_biz_doc", username="biz-doc", role_id="user"
    )

    with TestClient(create_app(settings)) as client:
        tok = client.post(
            "/api/v1/auth/admin/login",
            json={"username": "ops-admin", "password": "ValidAdminPass!2026"},
        ).json()["data"]["access_token"]
        admin_h = {"Authorization": f"Bearer {tok}"}

        # Create BOTH a knowledge_only project (L03) and an isolated warehouse project.
        for pid, pname, ptype in (
            ("proj_kb", "纯知识甲", "knowledge_only"),
            ("proj_dw", "数仓乙", "warehouse"),
        ):
            assert (
                client.post(
                    "/api/v1/projects",
                    headers=admin_h,
                    json={
                        "id": pid,
                        "name": pname,
                        "type": ptype,
                        "initial_members": [{"user_id": admin_res.user_id, "role_id": "admin"}],
                    },
                ).status_code
                == 201
            )

        # Ordinary `user` lacking `knowledge:assets` cannot inspect or upload Zone A docs.
        assert (
            client.get(
                "/api/v1/knowledge/proj_kb/zone-a/tree", headers=ordinary_headers
            ).status_code
            == 403
        )

        # Illegal folder path rejected.
        bad_folder = client.post(
            "/api/v1/knowledge/proj_kb/zone-a/folders",
            headers=admin_h,
            json={"folder_path": "../secret"},
        )
        assert bad_folder.status_code == 422
        assert bad_folder.json()["code"] == "DOC_INVALID_PATH"

        # Create multi-level directories.
        assert (
            client.post(
                "/api/v1/knowledge/proj_kb/zone-a/folders",
                headers=admin_h,
                json={"folder_path": "air/出票与销售/核心口径"},
            ).status_code
            == 201
        )

        md_v1 = (
            "# 出票口径规范 v1\n\n"
            "## 术语说明\n"
            "出票口径按净额统计。\n\n"
            "## 术语说明\n"
            "第二处同名标题用于核验锚点不冲突。\n"
        ).encode()
        pdf_bytes = _build_pdf_bytes(
            [["1. 总则", "适用航司与代理商渠道"], ["2. 退改口径", "退票手续费按客规收取"]],
            compress=True,
        )
        docx_bytes = _build_docx_bytes(
            [
                ("Heading1", "Word 结算规章"),
                (None, "第一条：净结算金额以清分账单为准。"),
            ]
        )

        # 1. Batch import Markdown, PDF, and Word under pure-knowledge project `proj_kb`.
        up1 = client.post(
            "/api/v1/knowledge/proj_kb/zone-a/documents",
            headers=admin_h,
            data={"folder_path": "air/出票与销售/核心口径"},
            files=[
                ("files", ("ticket_spec.md", md_v1, "text/markdown")),
                ("files", ("carrier_rules.pdf", pdf_bytes, "application/pdf")),
                (
                    "files",
                    (
                        "settlement.docx",
                        docx_bytes,
                        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    ),
                ),
            ],
        )
        assert up1.status_code == 200
        d1 = up1.json()["data"]
        assert d1["accepted_count"] == 3
        assert d1["duplicate_count"] == 0
        assert d1["failed_count"] == 0

        md_doc_id = next(i["doc_id"] for i in d1["items"] if i["filename"] == "ticket_spec.md")
        md_v1_id = next(i["version_id"] for i in d1["items"] if i["filename"] == "ticket_spec.md")
        pdf_doc_id = next(i["doc_id"] for i in d1["items"] if i["filename"] == "carrier_rules.pdf")
        docx_doc_id = next(i["doc_id"] for i in d1["items"] if i["filename"] == "settlement.docx")

        with sqlite3.connect(db_path) as conn:
            job_count_1 = conn.execute("SELECT COUNT(*) FROM background_jobs").fetchone()[0]
        assert job_count_1 == 3

        # 2. Re-uploading identical Markdown -> duplicate outcome, ZERO new version or job!
        up_dup = client.post(
            "/api/v1/knowledge/proj_kb/zone-a/documents",
            headers=admin_h,
            data={"folder_path": "air/出票与销售/核心口径"},
            files=[("files", ("ticket_spec.md", md_v1, "text/markdown"))],
        )
        assert up_dup.status_code == 200
        dup_data = up_dup.json()["data"]
        assert dup_data["accepted_count"] == 0
        assert dup_data["duplicate_count"] == 1
        assert dup_data["items"][0]["version_id"] == md_v1_id

        with sqlite3.connect(db_path) as conn:
            job_count_2 = conn.execute("SELECT COUNT(*) FROM background_jobs").fetchone()[0]
        assert job_count_2 == 3

        # 3. Upload v2 of `ticket_spec.md` + verify v1 historical reader & missing-version 404!
        md_v2 = ("# 出票口径规范 v2\n\n新增辅营条款。\n").encode()
        up_v2 = client.post(
            "/api/v1/knowledge/proj_kb/zone-a/documents",
            headers=admin_h,
            data={"folder_path": "air/出票与销售/核心口径"},
            files=[("files", ("ticket_spec.md", md_v2, "text/markdown"))],
        )
        assert up_v2.status_code == 200
        assert up_v2.json()["data"]["accepted_count"] == 1
        md_v2_id = up_v2.json()["data"]["items"][0]["version_id"]
        assert md_v2_id != md_v1_id

        read_v1 = client.get(
            f"/api/v1/knowledge/proj_kb/zone-a/documents/{md_doc_id}"
            f"?version_id={md_v1_id}&section_id=sec_3",
            headers=admin_h,
        )
        assert read_v1.status_code == 200
        rv1 = read_v1.json()["data"]
        assert rv1["active_version"]["version_number"] == 1
        assert rv1["editable"] is False
        assert rv1["highlighted_range"]["section_id"] == "sec_3"
        sec3_slice = rv1["lines"][
            rv1["highlighted_range"]["start_line"] - 1 : rv1["highlighted_range"]["end_line"]
        ]
        sec3_text = "\n".join(line["text"] for line in sec3_slice)
        assert "第二处同名标题" in sec3_text
        assert "出票口径按净额统计" not in sec3_text

        # Missing version MUST fail with 404 DOC_VERSION_NOT_FOUND, NEVER substitute v2!
        missing_ver = client.get(
            f"/api/v1/knowledge/proj_kb/zone-a/documents/{md_doc_id}?version_id=ver_nonexistent",
            headers=admin_h,
        )
        assert missing_ver.status_code == 404
        assert missing_ver.json()["code"] == "DOC_VERSION_NOT_FOUND"

        # Check PDF page numbers and Word paragraph indices preserved.
        pdf_detail = client.get(
            f"/api/v1/knowledge/proj_kb/zone-a/documents/{pdf_doc_id}",
            headers=admin_h,
        ).json()["data"]
        assert [ln["page_number"] for ln in pdf_detail["lines"]] == [1, 1, 2, 2]

        docx_detail = client.get(
            f"/api/v1/knowledge/proj_kb/zone-a/documents/{docx_doc_id}",
            headers=admin_h,
        ).json()["data"]
        assert [ln["paragraph_index"] for ln in docx_detail["lines"]] == [1, 2]

        # 4. Same filename in another directory creates a distinct document without conflict.
        up_same_name = client.post(
            "/api/v1/knowledge/proj_kb/zone-a/documents",
            headers=admin_h,
            data={"folder_path": "air/退改与税费"},
            files=[("files", ("ticket_spec.md", md_v1, "text/markdown"))],
        )
        assert up_same_name.status_code == 200
        assert up_same_name.json()["data"]["accepted_count"] == 1
        assert up_same_name.json()["data"]["items"][0]["doc_id"] != md_doc_id

        # 5. Mixed invalid batch: scanned PDF, sensitive credential text, XXE docx, zip-slip docx,
        #    and traversal filename give per-item reasons, queue ZERO jobs, leave v2 intact!
        secret_leak = b"# Leak\napi_key=sk-projsecret1234567890abcdef\n"
        mixed = client.post(
            "/api/v1/knowledge/proj_kb/zone-a/documents",
            headers=admin_h,
            data={"folder_path": "air/出票与销售/核心口径"},
            files=[
                ("files", ("scanned.pdf", _build_scanned_empty_pdf(), "application/pdf")),
                ("files", ("leak.md", secret_leak, "text/markdown")),
                (
                    "files",
                    (
                        "xxe.docx",
                        _build_docx_bytes([("Heading1", "Hi")], xxe_inject=True),
                        "application/octet-stream",
                    ),
                ),
                (
                    "files",
                    (
                        "slip.docx",
                        _build_docx_bytes([("Heading1", "Hi")], zip_slip=True),
                        "application/octet-stream",
                    ),
                ),
                ("files", ("../evil.md", b"# Hi\nhello\n", "text/markdown")),
                ("files", ("notes.txt", b"plain text", "text/plain")),
            ],
        )
        assert mixed.status_code == 200
        m_data = mixed.json()["data"]
        assert m_data["accepted_count"] == 0
        assert m_data["failed_count"] == 6
        err_by_file = {i["filename"]: i["error_code"] for i in m_data["items"]}
        assert err_by_file["scanned.pdf"] == "DOC_NO_READABLE_TEXT"
        assert err_by_file["leak.md"] == "DOC_SENSITIVE_CONTENT"
        assert err_by_file["xxe.docx"] == "DOC_UNSAFE_XML"
        assert err_by_file["slip.docx"] == "DOC_ARCHIVE_UNSAFE"
        assert err_by_file["../evil.md"] == "DOC_INVALID_PATH"
        assert err_by_file["notes.txt"] == "DOC_UNSUPPORTED_FORMAT"
        # Matched secret MUST NOT appear in error response!
        assert "sk-projsecret1234567890abcdef" not in mixed.text

        # Existing latest v2 document remains completely intact.
        after_bad = client.get(
            f"/api/v1/knowledge/proj_kb/zone-a/documents/{md_doc_id}",
            headers=admin_h,
        )
        assert after_bad.status_code == 200
        assert after_bad.json()["data"]["active_version"]["version_id"] == md_v2_id

        # Cross-project access to `proj_kb` document from `proj_dw` is rejected (404 NOT_FOUND).
        cross_proj = client.get(
            f"/api/v1/knowledge/proj_dw/zone-a/documents/{md_doc_id}",
            headers=admin_h,
        )
        assert cross_proj.status_code == 404

        # Tree search & pagination check.
        tree_search = client.get(
            "/api/v1/knowledge/proj_kb/zone-a/tree?search=Word&page=1&page_size=2",
            headers=admin_h,
        )
        assert tree_search.status_code == 200
        assert tree_search.json()["data"]["total"] == 1
        assert tree_search.json()["data"]["items"][0]["doc_id"] == docx_doc_id

        # Archived project rejects new uploads with 409 PROJECT_ARCHIVED_READ_ONLY.
        assert (
            client.patch(
                "/api/v1/projects/proj_kb",
                headers=admin_h,
                json={"status": "archived"},
            ).status_code
            == 200
        )
        arch_up = client.post(
            "/api/v1/knowledge/proj_kb/zone-a/documents",
            headers=admin_h,
            data={"folder_path": ""},
            files=[("files", ("blocked.md", b"# X\ncontent\n", "text/markdown"))],
        )
        assert arch_up.status_code == 409
        assert arch_up.json()["code"] == "PROJECT_ARCHIVED_READ_ONLY"


_ZONE_A = "/api/v1/knowledge/proj_jobs/zone-a"


@pytest.fixture
def zone_a_client(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
) -> Iterator[tuple[TestClient, sqlite3.Connection]]:
    settings, db_path = migrated_settings_factory()
    headers = _seed_user_headers(settings, user_id="usr_jobs", username="jobs", role_id="admin")
    with TestClient(create_app(settings), raise_server_exceptions=False) as client:
        client.headers.update(headers)
        response = client.post(
            "/api/v1/projects",
            json={
                "id": "proj_jobs",
                "name": "迁移任务",
                "type": "knowledge_only",
                "initial_members": [{"user_id": "usr_jobs", "role_id": "admin"}],
            },
        )
        assert response.status_code == 201, response.text
        conn = sqlite3.connect(db_path, isolation_level=None)
        try:
            yield client, conn
        finally:
            conn.close()


def _upload_rules(client: TestClient) -> httpx.Response:
    return client.post(
        f"{_ZONE_A}/documents",
        files={
            "files": ("rules.md", "# 出票口径规范\n出票口径按净额统计。".encode(), "text/markdown")
        },
    )


@pytest.mark.parametrize("retry", [False, True])
def test_document_job_link_is_atomic(
    zone_a_client: tuple[TestClient, sqlite3.Connection], retry: bool
) -> None:
    client, conn = zone_a_client
    if retry:
        item = _upload_rules(client).json()["data"]["items"][0]
        conn.execute("UPDATE zone_a_migration_tasks SET status='failed', error_code='TIMEOUT'")
        conn.execute("UPDATE zone_a_documents SET migration_status='failed'")
    conn.execute("""
        CREATE TRIGGER fail_link BEFORE UPDATE OF job_id ON zone_a_migration_tasks
        WHEN NEW.job_id IS NOT NULL BEGIN SELECT RAISE(ABORT, 'link failed'); END
    """)
    if retry:
        response = client.post(f"{_ZONE_A}/migration-tasks/{item['task_id']}/retry")
    else:
        response = _upload_rules(client)
    assert response.is_error
    assert conn.execute("SELECT count(*) FROM background_jobs").fetchone() == (int(retry),)
    if retry:
        assert conn.execute(
            "SELECT status, attempt_count, job_id, error_code FROM zone_a_migration_tasks"
        ).fetchall() == [("failed", 1, item["job_id"], "TIMEOUT")]
        assert conn.execute("SELECT migration_status FROM zone_a_documents").fetchall() == [
            ("failed",)
        ]
    else:
        assert conn.execute("SELECT count(*) FROM zone_a_documents").fetchone() == (0,)
        assert conn.execute("SELECT count(*) FROM zone_a_document_versions").fetchone() == (0,)
        assert conn.execute("SELECT count(*) FROM zone_a_migration_tasks").fetchone() == (0,)


@pytest.mark.parametrize("job_exists", [False, True])
def test_duplicate_repairs_pending_job_link(
    zone_a_client: tuple[TestClient, sqlite3.Connection], job_exists: bool
) -> None:
    client, conn = zone_a_client
    item = _upload_rules(client).json()["data"]["items"][0]
    conn.execute("UPDATE zone_a_migration_tasks SET job_id=NULL")
    if not job_exists:
        conn.execute("DELETE FROM background_jobs")
    duplicate = _upload_rules(client).json()["data"]["items"][0]
    assert duplicate["outcome"] == "duplicate"
    assert duplicate["task_id"] == item["task_id"]
    assert duplicate["job_id"]
    if job_exists:
        assert duplicate["job_id"] == item["job_id"]
    assert conn.execute("SELECT job_id FROM background_jobs").fetchall() == [(duplicate["job_id"],)]
    assert conn.execute("SELECT job_id FROM zone_a_migration_tasks").fetchall() == [
        (duplicate["job_id"],)
    ]


def test_retry_repairs_previous_attempt_link_without_incrementing_again(
    zone_a_client: tuple[TestClient, sqlite3.Connection],
) -> None:
    client, conn = zone_a_client
    item = _upload_rules(client).json()["data"]["items"][0]
    conn.execute("UPDATE zone_a_migration_tasks SET attempt_count=2")
    url = f"{_ZONE_A}/migration-tasks/{item['task_id']}/retry"
    response = client.post(url)
    assert response.status_code == 200
    task = response.json()["data"]
    assert task["attempt_count"] == 2
    assert task["job_id"] != item["job_id"]
    assert conn.execute(
        "SELECT job_id FROM background_jobs WHERE input_version='retry-2'"
    ).fetchall() == [(task["job_id"],)]
    assert client.post(url).status_code == 409


@pytest.mark.parametrize("error_code", ["UNKNOWN_JOB_KIND", "MIGRATION_FAILED"])
def test_duplicate_repairs_only_unhandled_migration_jobs(
    zone_a_client: tuple[TestClient, sqlite3.Connection], error_code: str
) -> None:
    client, conn = zone_a_client
    item = _upload_rules(client).json()["data"]["items"][0]
    conn.execute("UPDATE background_jobs SET state='failed', error_code=?", (error_code,))
    duplicate = _upload_rules(client).json()["data"]["items"][0]
    assert duplicate["task_id"] == item["task_id"]
    pending = conn.execute(
        "SELECT job_id FROM background_jobs WHERE state='pending_dispatch'"
    ).fetchall()
    if error_code == "UNKNOWN_JOB_KIND":
        assert duplicate["job_id"] != item["job_id"]
        assert pending == [(duplicate["job_id"],)]
    else:
        assert duplicate["job_id"] == item["job_id"]
        assert pending == []
