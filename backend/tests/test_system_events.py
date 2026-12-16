"""Tests for paginated system events, project context guards, and OpenAPI contract sync."""

import json
import sqlite3
from collections.abc import Callable
from pathlib import Path

from fastapi.testclient import TestClient
from test_projects import _setup_admin_and_member

from semantica_agent.app import create_app
from semantica_agent.config import Settings
from semantica_agent.openapi_export import build_openapi_document


def test_system_events_pagination_filters_and_persistence(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
) -> None:
    settings, db_path = migrated_settings_factory()
    admin, _, _ = _setup_admin_and_member(settings)
    with TestClient(create_app(settings), headers=admin) as client:
        # Initial bootstrap row exists once.
        init_list = client.get("/api/v1/system/events", params={"page": 1, "page_size": 10})
        assert init_list.status_code == 200
        assert init_list.json()["data"]["total"] == 1

        # Create 3 events across two projects.
        for idx in range(1, 4):
            project = "air-dw" if idx <= 2 else "knowledge-only"
            created = client.post(
                "/api/v1/system/events",
                json={
                    "project_id": project,
                    "category": "note",
                    "severity": "info",
                    "title": f"测试巡检记录 {idx}",
                    "detail": f"详细描述内容 {idx}",
                },
                headers={"X-Request-Id": f"req_create_{idx}", "X-Semantica-Project": project},
            )
            assert created.status_code == 201
            assert created.json()["data"]["project_id"] == project
            assert created.json()["data"]["request_id"] == f"req_create_{idx}"

        # Server pagination: page_size=2 over total=4 -> 2 pages.
        page1 = client.get("/api/v1/system/events", params={"page": 1, "page_size": 2})
        page2 = client.get("/api/v1/system/events", params={"page": 2, "page_size": 2})
        assert page1.status_code == 200
        assert page2.status_code == 200
        assert page1.json()["data"]["total"] == 4
        assert page1.json()["data"]["total_pages"] == 2
        assert len(page1.json()["data"]["items"]) == 2
        assert len(page2.json()["data"]["items"]) == 2

        # Filter by project_id and search.
        filtered = client.get(
            "/api/v1/system/events",
            params={"project_id": "air-dw", "search": "巡检记录 2"},
        )
        assert filtered.status_code == 200
        assert filtered.json()["data"]["total"] == 1
        assert filtered.json()["data"]["items"][0]["title"] == "测试巡检记录 2"

        # Empty search returns 200 empty list (distinct from error).
        empty = client.get("/api/v1/system/events", params={"search": "no_such_event_xyz"})
        assert empty.status_code == 200
        assert empty.json()["data"] == {
            "items": [],
            "page": 1,
            "page_size": 10,
            "total": 0,
            "total_pages": 0,
        }

    with sqlite3.connect(db_path) as conn:
        count = conn.execute("SELECT COUNT(*) FROM system_events").fetchone()[0]
    assert count == 4


def test_system_events_negative_validation_conflict_auth_and_isolation(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
) -> None:
    settings, db_path = migrated_settings_factory()
    admin, _, _ = _setup_admin_and_member(settings)
    with TestClient(create_app(settings), headers=admin) as client:
        # 1. Invalid payload -> 422 VALIDATION_ERROR without persisting.
        bad_post = client.post(
            "/api/v1/system/events",
            json={
                "project_id": "air-dw",
                "category": "note",
                "severity": "info",
                "title": "ab",
                "detail": "   ",
            },
            headers={"X-Request-Id": "req_bad_422"},
        )
        assert bad_post.status_code == 422
        assert bad_post.json()["code"] == "VALIDATION_ERROR"
        assert bad_post.json()["request_id"] == "req_bad_422"
        assert len(bad_post.json()["data"]["errors"]) >= 1

        # 2. Conflicting project_id query vs X-Semantica-Project header -> 400.
        conflict = client.get(
            "/api/v1/system/events",
            params={"project_id": "air-dw"},
            headers={"X-Semantica-Project": "knowledge-only"},
        )
        assert conflict.status_code == 400
        assert conflict.json()["code"] == "PROJECT_CONTEXT_CONFLICT"

        # 3. Malformed / expired Bearer token -> 401 AUTH_TOKEN_EXPIRED.
        unauth = client.get(
            "/api/v1/system/events",
            headers={"Authorization": "Bearer expired"},
        )
        assert unauth.status_code == 401
        assert unauth.json()["code"] == "AUTH_TOKEN_EXPIRED"

        # 4. Cross-project detail access -> 403 IAM_PERMISSION_DENIED.
        created = client.post(
            "/api/v1/system/events",
            json={
                "project_id": "air-dw",
                "category": "note",
                "severity": "info",
                "title": "项目甲事件",
                "detail": "仅属于项目甲",
            },
        )
        event_id = created.json()["data"]["id"]
        cross_project = client.get(
            f"/api/v1/system/events/{event_id}",
            params={"project_id": "knowledge-only"},
        )
        assert cross_project.status_code == 403
        assert cross_project.json()["code"] == "IAM_PERMISSION_DENIED"

    with sqlite3.connect(db_path) as conn:
        # Only bootstrap + 1 valid created row persisted.
        count = conn.execute("SELECT COUNT(*) FROM system_events").fetchone()[0]
    assert count == 2


def test_openapi_contract_snapshot_is_in_sync() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    contract_path = repo_root / "web" / "contract" / "openapi.json"
    assert contract_path.is_file(), "Missing web/contract/openapi.json"
    saved = json.loads(contract_path.read_text(encoding="utf-8"))
    current = build_openapi_document()
    assert saved == current, "OpenAPI contract drifted; run uv run semantica-openapi"
