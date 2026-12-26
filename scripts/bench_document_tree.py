"""Run in backend with PYTHONPATH=src:tests pytest -qs ../scripts/bench_document_tree.py."""

import json
from datetime import UTC, datetime
from hashlib import sha256

import pytest
import test_postgres_projects
from bench_common import measure
from semantica_agent.modules.documents.models import (
    ZoneADocument,
    ZoneADocumentVersion,
    ZoneAFolder,
)
from sqlalchemy import delete, insert
from sqlalchemy.orm import Session
from test_project_pg import BASE, PAYLOAD

pg = test_postgres_projects.pg
STAMP = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.mark.parametrize(("size", "folders"), [(10, 10), (5000, 2500), (20000, 20)])
def test_folder_tree(pg, size, folders):
    """Use a disposable server with real runtime grants and a deterministic document inventory."""
    client, admin, _, _, uid = pg
    pid = f"pg_tree_{size}"
    client.post(BASE, json=dict(PAYLOAD, id=pid)).raise_for_status()
    with Session(admin) as db, db.begin():
        for i in range(size):
            common = {
                "project_id": pid,
                "doc_id": f"d{size}_{i}",
                "file_format": "markdown",
                "created_by": uid,
                "created_at": STAMP,
            }
            db.add(
                ZoneADocument(
                    **common,
                    folder_path=f"业务/{i % folders % 100}/场景{i % folders}",
                    title=f"口径{i}",
                    filename=f"{i}.md",
                    latest_version_id=f"v{size}_{i}",
                    latest_version_number=1,
                    updated_at=STAMP,
                )
            )
            text = f"# 口径{i}\n" + "每月统计有效订单。\n" * 64 + ("A类" if i % 3 == 0 else "B类")
            db.add(
                ZoneADocumentVersion(
                    **common,
                    version_id=f"v{size}_{i}",
                    version_number=1,
                    content_sha256=sha256(text.encode()).hexdigest(),
                    parser_version="zone_a_parser_v2",
                    file_size_bytes=len(text.encode()),
                    normalized_text=text,
                    lines_json="[]",
                    sections_json="[]",
                )
            )
    url = f"/api/v1/knowledge/{pid}/zone-a/tree"

    def query(name, params, total, matching):
        def validate(response):
            response.raise_for_status()
            result = response.json()["data"]
            assert result["total"] == total
            assert result["folders"][0]["doc_count"] == size
            assert result["folders"][0]["matching_count"] == matching
            return result

        measure(
            f"documents/tree/{size}/{name}",
            lambda: client.get(url, params=params),
            result=validate,
        )

    query("all", {}, size, size)
    query("leaf", {"folder_path": "业务/1/场景1", "page_size": 1, "page": 2}, size // folders, size)
    query("search/page2", {"search": " a类 ", "page": 2}, (size + 2) // 3, (size + 2) // 3)


def test_folder_creation(pg):
    client, admin, _, _, uid = pg
    pid, size = "pg_folders", 10000
    client.post(BASE, json=dict(PAYLOAD, id=pid)).raise_for_status()
    with Session(admin) as db, db.begin():
        db.execute(
            insert(ZoneAFolder),
            [
                {
                    "project_id": pid,
                    "folder_id": f"f{i}",
                    "folder_path": f"分类{i}",
                    "created_at": STAMP,
                    "created_by": uid,
                }
                for i in range(size)
            ],
        )
    path = "分类1/总账/应付/明细"
    url = f"/api/v1/knowledge/{pid}/zone-a/folders"

    def remove_children():
        with admin.begin() as conn:
            conn.execute(
                delete(ZoneAFolder).where(
                    ZoneAFolder.project_id == pid,
                    ZoneAFolder.folder_path.startswith("分类1/"),
                )
            )

    def validate(response):
        response.raise_for_status()
        data = response.json()["data"]
        assert data["path"] == path
        return data

    for name, prepare in (("insert", remove_children), ("repeat", None)):
        measure(
            f"documents/folders/{size}/{name}",
            lambda: client.post(url, json={"folder_path": path}),
            prepare=prepare,
            result=validate,
        )


@pytest.mark.parametrize(("count", "nlines"), [(1, 10), (128, 1024)])
def test_versioned_reader(pg, count, nlines):
    client, admin, _, _, uid = pg
    pid = f"pg_reader{count}"
    client.post(BASE, json=dict(PAYLOAD, id=pid)).raise_for_status()
    doc_id = f"reader{count}"
    common = {
        "project_id": pid,
        "doc_id": doc_id,
        "file_format": "markdown",
        "created_by": uid,
        "created_at": STAMP,
    }
    sections = [
        {
            "section_id": "s1",
            "title": "总账",
            "level": 1,
            "start_line": 1,
            "end_line": nlines,
        }
    ]
    with Session(admin) as db, db.begin():
        db.add(
            ZoneADocument(
                **common,
                title="总账",
                filename=f"{count}.md",
                updated_at=STAMP,
                latest_version_id=f"{doc_id}_{count}",
                latest_version_number=count,
            )
        )
        db.flush()
        for n in range(1, count + 1):
            lines = [
                {
                    "section_id": "s1",
                    "line_no": i,
                    "text": f"总账修订 {n} 条款 {i} 单位为人民币元。",
                }
                for i in range(1, nlines + 1)
            ]
            text = "\n".join(line["text"] for line in lines)
            db.add(
                ZoneADocumentVersion(
                    **common,
                    version_id=f"{doc_id}_{n}",
                    version_number=n,
                    content_sha256=sha256(text.encode()).hexdigest(),
                    parser_version="zone_a_parser_v2",
                    file_size_bytes=len(text.encode()),
                    normalized_text=text,
                    lines_json=json.dumps(lines, ensure_ascii=False),
                    sections_json=json.dumps(sections),
                )
            )
    url = f"/api/v1/knowledge/{pid}/zone-a/documents/{doc_id}"

    def validate(response, expected):
        response.raise_for_status()
        data = response.json()["data"]
        assert len(data["versions"]) == count and len(data["lines"]) == nlines
        assert data["active_version"]["version_number"] == expected
        return data

    for n in sorted({1, count}):
        params = {"version_id": f"{doc_id}_{n}", "section_id": "s1"} if n < count else {}
        measure(
            f"documents/detail/{count}/v{n}",
            lambda params=params: client.get(url, params=params),
            result=lambda response, n=n: validate(response, n),
        )
