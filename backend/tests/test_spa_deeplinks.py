"""Tests for SPA deep-link serving, asset 404 behavior, and JSON API fallbacks."""

from collections.abc import Callable
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from semantica_agent.app import create_app
from semantica_agent.config import Settings


@pytest.mark.parametrize(
    "deep_link",
    [
        "/",
        "/ask",
        "/p/air-dw/knowledge/semantics",
        "/p/air-dw/builds/diff",
        "/p/air-dw/distillation/alignment",
        "/settings",
    ],
)
def test_spa_deeplink_returns_index_html(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
    static_dist_factory: Callable[..., Path],
    deep_link: str,
) -> None:
    dist_dir = static_dist_factory()
    settings, _ = migrated_settings_factory(static_dir=dist_dir)

    with TestClient(create_app(settings)) as client:
        resp = client.get(deep_link)

    assert resp.status_code == 200
    assert "text/html" in resp.headers["content-type"]
    assert resp.headers.get("cache-control") == "no-cache"
    assert "<div id='root'></div>" in resp.text


def test_missing_static_asset_returns_404_not_html(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
    static_dist_factory: Callable[..., Path],
) -> None:
    dist_dir = static_dist_factory()
    settings, _ = migrated_settings_factory(static_dir=dist_dir)

    with TestClient(create_app(settings)) as client:
        existing = client.get("/assets/index-1234.js")
        missing = client.get("/assets/missing-9999.js")
        manifest = client.get("/build-meta.json")
        unknown_mcp = client.post("/mcp/air-dw/unknown")

    assert existing.status_code == 200
    assert "semantica" in existing.text
    assert missing.status_code == 404
    assert "<div id='root'>" not in missing.text
    assert manifest.status_code == 200
    assert manifest.json()["bundle_hash"] == "deadbeef1234"
    assert unknown_mcp.status_code == 404
    assert unknown_mcp.json()["code"] == "NOT_FOUND"
