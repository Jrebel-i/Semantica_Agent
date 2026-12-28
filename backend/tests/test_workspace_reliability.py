"""Regression coverage for workspace upload budgets and stale writes."""

import io
import zipfile
from threading import get_ident

import pytest
from starlette.datastructures import UploadFile
from test_document_snapshots import kb as kb

from semantica_agent.modules.workspace import router

SKILLS = "/api/v1/me/skills"
UPLOAD = SKILLS + "/upload"
ENV = "/api/v1/me/env-vars"
PACKAGE = {"files": ("SKILL.md", b"---\nname: helper\n---\n# import")}


def test_upload_reads_chunks_and_runs_business_logic_off_loop(kb, monkeypatch):
    client, _ = kb
    reads, workers = [], []
    read = UploadFile.read
    save = router.upload_personal_skill_package

    async def record_read(file, size=-1):
        reads.append((size, get_ident()))
        return await read(file, size)

    def record_save(*args, **kwargs):
        workers.append(get_ident())
        return save(*args, **kwargs)

    monkeypatch.setattr(UploadFile, "read", record_read)
    monkeypatch.setattr(router, "upload_personal_skill_package", record_save)
    content = PACKAGE["files"][1] + b"x" * 200_000
    response = client.post(UPLOAD, files={"files": ("SKILL.md", content)})
    assert response.status_code == 200
    assert response.json()["data"]["skill"]["total_size_bytes"] == len(content)
    assert len(reads) > 2 and all(0 < size < len(content) for size, _ in reads)
    assert len(workers) == 1 and workers[0] != reads[0][1]


@pytest.mark.parametrize("sizes", [(1026, 1), (900, 900, 900, 900, 900, 1)])
def test_upload_stops_at_first_excess_byte_and_closes_files(kb, monkeypatch, sizes):
    client, settings = kb
    monkeypatch.setattr(settings, "skill_max_file_bytes", 1024)
    monkeypatch.setattr(settings, "skill_max_upload_bytes", 4096)
    read, close = UploadFile.read, UploadFile.close
    consumed, closed = [], set()

    async def record_read(file, size=-1):
        data = await read(file, size)
        consumed.append(len(data))
        return data

    async def record_close(file):
        await close(file)
        closed.add(file.filename)

    monkeypatch.setattr(UploadFile, "read", record_read)
    monkeypatch.setattr(UploadFile, "close", record_close)
    files = [("files", (f"{i}.md", b"x" * size)) for i, size in enumerate(sizes)]
    response = client.post(UPLOAD, files=files)
    assert response.status_code == 422
    assert response.json()["code"] == "SKILL_SIZE_LIMIT_EXCEEDED"
    assert sum(consumed) == (1025 if sizes[0] > 1024 else 4097)
    assert len(closed) == len(files)


def test_zip_upload_uses_package_budget_for_outer_archive_and_stops_when_exceeded(kb, monkeypatch):
    client, settings = kb
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("helper/SKILL.md", b"---\nname: helper\n---\n# multi\n" + b"a" * (600 * 1024))
        zf.writestr("helper/references/extra.md", b"b" * (600 * 1024))
    archive = buf.getvalue()
    assert settings.skill_max_file_bytes < len(archive) < settings.skill_max_upload_bytes

    preview = client.post(
        UPLOAD,
        files={"files": ("helper.zip", archive, "application/zip")},
        data={"preview_only": "true"},
    )
    assert preview.status_code == 200
    assert preview.json()["data"]["preview"]["name"] == "helper"

    imported = client.post(
        UPLOAD,
        files={"files": ("helper.zip", archive, "application/zip")},
    )
    assert imported.status_code == 200
    assert imported.json()["data"]["skill"]["file_count"] == 2

    monkeypatch.setattr(settings, "skill_max_upload_bytes", 100 * 1024)
    read, close = UploadFile.read, UploadFile.close
    consumed, closed = [], set()

    async def record_read(file, size=-1):
        data = await read(file, size)
        consumed.append(len(data))
        return data

    async def record_close(file):
        await close(file)
        closed.add(file.filename)

    monkeypatch.setattr(UploadFile, "read", record_read)
    monkeypatch.setattr(UploadFile, "close", record_close)
    oversized = client.post(
        UPLOAD,
        files={"files": ("too-big.zip", archive, "application/zip")},
    )
    assert oversized.status_code == 422
    assert oversized.json()["code"] == "SKILL_SIZE_LIMIT_EXCEEDED"
    assert sum(consumed) == 100 * 1024 + 1
    assert closed == {"too-big.zip"}


def test_zip_upload_exceeding_default_5mib_limit_stops_at_first_excess_byte(kb, monkeypatch):
    client, settings = kb
    assert settings.skill_max_upload_bytes == 5 * 1024 * 1024
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("big/SKILL.md", b"---\nname: big\n---\n# big\n")
        for idx in range(6):
            zf.writestr(f"big/part_{idx}.txt", b"z" * (950 * 1024))
    oversized_blob = buf.getvalue()
    assert zipfile.is_zipfile(io.BytesIO(oversized_blob))
    assert len(oversized_blob) > settings.skill_max_upload_bytes
    read, close = UploadFile.read, UploadFile.close
    consumed, closed = [], set()

    async def record_read(file, size=-1):
        data = await read(file, size)
        consumed.append(len(data))
        return data

    async def record_close(file):
        await close(file)
        closed.add(file.filename)

    monkeypatch.setattr(UploadFile, "read", record_read)
    monkeypatch.setattr(UploadFile, "close", record_close)
    resp = client.post(
        UPLOAD,
        files={"files": ("over5m.zip", oversized_blob, "application/zip")},
    )
    assert resp.status_code == 422
    assert resp.json()["code"] == "SKILL_SIZE_LIMIT_EXCEEDED"
    assert sum(consumed) == settings.skill_max_upload_bytes + 1
    assert closed == {"over5m.zip"}


@pytest.mark.parametrize(
    "raw_date",
    ["2026-02-30", "!!timestamp 2026-02", "!!timestamp 2026-02-XX"],
)
def test_impossible_yaml_date_is_invalid_package(kb, raw_date):
    client, _ = kb
    content = f"---\nname: helper\ndate: {raw_date}\n---\n# hello".encode()
    response = client.post(UPLOAD, files={"files": ("SKILL.md", content)})
    assert response.status_code == 422
    assert response.json()["code"] == "SKILL_INVALID_PACKAGE"


@pytest.mark.parametrize("operation", ["create", "edit"])
def test_online_content_limit_counts_utf8_bytes(kb, operation):
    client, _ = kb
    content = "汉" * 349525 + "a"
    saved = client.post(SKILLS, json={"name": "helper", "content": content}).json()["data"]
    assert saved["total_size_bytes"] == 1024 * 1024
    if operation == "create":
        response = client.post(SKILLS, json={"name": "another", "content": content + "b"})
    else:
        response = client.patch(f"{SKILLS}/{saved['skill_id']}", json={"content": content + "b"})
    assert response.status_code == 422
    assert response.json()["code"] == "SKILL_SIZE_LIMIT_EXCEEDED"
    assert client.get(SKILLS).json()["data"]["items"] == [saved]


def test_stale_replacement_preserves_other_tabs_new_variable(kb):
    client, _ = kb
    empty = client.get(ENV).json()["data"].get("version")
    assert empty and client.get(ENV).json()["data"]["version"] == empty
    x = {"key": "REPORT_X", "value": "one"}
    y = {"key": "REPORT_Y", "value": "two"}
    initial = client.put(ENV, json={"env_vars": [x], "expected_version": empty}).json()["data"]
    old = initial["version"]
    assert old != empty and client.get(ENV).json()["data"] == initial
    latest = client.put(ENV, json={"env_vars": [y, x], "expected_version": old}).json()["data"]
    response = client.put(ENV, json={"env_vars": [dict(x, value="stale")], "expected_version": old})
    assert response.status_code == 409
    assert response.json()["code"] == "ENV_VARS_VERSION_CONFLICT"
    assert client.get(ENV).json()["data"] == latest
    assert [item["key"] for item in latest["items"]] == ["REPORT_X", "REPORT_Y"]


def test_overwrite_checks_identity_and_version_inside_write(kb):
    client, _ = kb
    saved = client.post(SKILLS, json={"name": "helper", "content": "one"}).json()["data"]
    preview = client.post(UPLOAD, files=PACKAGE, data={"preview_only": "true"}).json()["data"][
        "preview"
    ]
    path = f"{SKILLS}/{saved['skill_id']}"
    latest = client.patch(path, json={"content": "two"}).json()["data"]
    assert latest["version"] == 2

    def overwrite(skill_id, version):
        return client.post(
            UPLOAD,
            files=PACKAGE,
            data={
                "conflict_strategy": "overwrite",
                "expected_skill_id": skill_id,
                "expected_version": version,
            },
        )

    for response in (
        overwrite(preview["existing_skill_id"], preview["existing_version"]),
        overwrite("other", 2),
    ):
        assert response.status_code == 409
        assert response.json()["code"] == "SKILL_VERSION_CONFLICT"
    assert client.get(SKILLS).json()["data"]["items"] == [latest]
    assert overwrite(saved["skill_id"], 2).json()["data"]["skill"]["version"] == 3
    assert client.delete(path).status_code == 200
    assert overwrite(saved["skill_id"], 3).status_code == 409
    assert client.get(SKILLS).json()["data"]["items"] == []
