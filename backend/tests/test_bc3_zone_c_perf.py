"""Regression & performance tests for BC3 Zone C caching, SQL pagination, and ledger slimming."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from identity_helpers import create_project, login_admin, seed_admin
from native_adp_helpers import build_release, commit_adp, data, prepare
from native_air import ONTOLOGY as AIR_ONTOLOGY
from native_air import reviewed
from sqlalchemy import event
from test_document_snapshots import kb as kb  # noqa: F401
from test_native_adp import member
from test_native_scenarios_pending import files, tree
from test_scenario_catalog import AIR, BASE
from test_zone_b_publication import warehouse as warehouse  # noqa: F401

from semantica_agent.app import create_app
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.semantics import catalog, join_proofs, ossie, router
from semantica_agent.modules.semantics.git_repo import ZoneCGitAdapter
from semantica_agent.modules.semantics.ledger import analyze
from semantica_agent.modules.semantics.mapping_types import MappingAsset
from semantica_agent.modules.semantics.models import ZoneCCommitRun, ZoneCEntity, ZoneCFile


def test_zone_c_commit_keyed_caches_hit_miss_and_isolate(warehouse, monkeypatch):  # noqa: F811
    from test_build_sources import prepare_warehouse

    client = warehouse[0]
    prepare_warehouse(warehouse)
    commit1 = reviewed(client, "proj_dw", {AIR_ONTOLOGY: AIR}, "update")
    sha1 = commit1["commit_sha"]
    rid1 = build_release(client)

    # 1. Scenarios endpoint caches Git tree & build_assets by (engine, git_root, project, commit)
    read_calls = 0
    build_calls = 0
    orig_read_tree = ZoneCGitAdapter.read_tree
    orig_build_assets = catalog.build_assets

    def counted_read_tree(self, commit_sha: str):
        nonlocal read_calls
        read_calls += 1
        return orig_read_tree(self, commit_sha)

    def counted_build_assets(*args, **kwargs):
        nonlocal build_calls
        build_calls += 1
        return orig_build_assets(*args, **kwargs)

    monkeypatch.setattr(ZoneCGitAdapter, "read_tree", counted_read_tree)
    monkeypatch.setattr(catalog, "build_assets", counted_build_assets)

    scenarios_url = "/api/v1/knowledge/proj_dw/zone-c/entities/scenarios"
    r1 = data(client.get(scenarios_url))
    assert r1["commit_sha"] == sha1
    assert read_calls == 1 and build_calls == 1

    # Second call with same commit hits cache: zero Git reads & zero build_assets
    r2 = data(client.get(scenarios_url, params={"search": "adp"}))
    assert r2["commit_sha"] == sha1 and r2["items"]["total"] == 1
    assert read_calls == 1 and build_calls == 1

    # Mutating returned dict cannot poison cached assets
    r2["items"]["items"][0]["display_name"] = "MUTATED"
    r3 = data(client.get(scenarios_url, params={"search": "adp"}))
    assert r3["items"]["items"][0]["display_name"] == "机票 ADP"
    assert read_calls == 1 and build_calls == 1

    # New commit misses cleanly
    commit2 = reviewed(
        client,
        "proj_dw",
        {AIR_ONTOLOGY: AIR.replace("机票业务", "机票新口径")},
        "update",
    )
    sha2 = commit2["commit_sha"]
    assert sha2 != sha1
    reads_before_sha2 = read_calls
    r4 = data(client.get(scenarios_url))
    assert r4["commit_sha"] == sha2
    assert "机票新口径" in str(r4)
    assert read_calls == reads_before_sha2 + 1 and build_calls == 2

    # Historical pinned sha1 still hits sha1 cache cleanly
    r5 = data(client.get(scenarios_url, params={"commit_sha": sha1}))
    assert r5["commit_sha"] == sha1 and "机票新口径" not in str(r5)
    assert read_calls == reads_before_sha2 + 1 and build_calls == 2

    # 2. Ossie export endpoint caches per (engine, project, release, commit, manifest, scope)
    ossie_url = "/api/v1/knowledge/proj_dw/export/ossie"
    ossie_build_calls = 0
    orig_ossie_build = ossie.build_assets

    def counted_ossie_build(*args, **kwargs):
        nonlocal ossie_build_calls
        ossie_build_calls += 1
        return orig_ossie_build(*args, **kwargs)

    monkeypatch.setattr(ossie, "build_assets", counted_ossie_build)

    reads_before_ossie = read_calls
    preview_1 = client.get(ossie_url, params={"preview": "true", "release_id": rid1})
    assert preview_1.status_code == 200
    assert read_calls == reads_before_ossie + 1
    assert ossie_build_calls == 1

    # Zip download + repeated preview for same release_id & scope hit cache (0 Git, 0 build_assets)
    zip_1 = client.get(ossie_url, params={"release_id": rid1})
    preview_2 = client.get(ossie_url, params={"preview": "true", "release_id": rid1})
    assert zip_1.status_code == 200 and preview_2.status_code == 200
    assert preview_2.json()["data"] == preview_1.json()["data"]
    assert read_calls == reads_before_ossie + 1
    assert ossie_build_calls == 1

    # Different scope reuses _published_tree cache (still 0 extra Git reads!)
    scoped_preview = client.get(
        ossie_url, params={"preview": "true", "release_id": rid1, "scope": "ontology"}
    )
    assert scoped_preview.status_code == 200
    assert read_calls == reads_before_ossie + 1
    assert ossie_build_calls == 2

    # Build a new release for sha2 -> automatic miss
    rid2 = build_release(client)
    assert rid2 != rid1
    reads_before_new_export = read_calls
    preview_new = client.get(ossie_url, params={"preview": "true"})
    assert preview_new.status_code == 200
    assert preview_new.json()["data"]["release_id"] == rid2
    assert read_calls == reads_before_new_export + 1
    assert ossie_build_calls == 3

    # 3. Published catalog endpoint caches deep-copied catalog & keeps evidence_base isolated
    pub_url = "/api/v1/knowledge/proj_dw/zone-c/published"
    asset_build_calls = 0
    orig_published_asset = router.PublishedAsset

    def counted_published_asset(*args, **kwargs):
        nonlocal asset_build_calls
        asset_build_calls += 1
        return orig_published_asset(*args, **kwargs)

    monkeypatch.setattr(router, "PublishedAsset", counted_published_asset)

    pub1 = data(client.get(pub_url))
    assert pub1["release_id"] == rid2
    assert pub1["evidence_base_sha256"] is not None
    assert asset_build_calls > 0
    first_count = asset_build_calls

    # Second call for rid2 hits _PUBLISHED_CATALOG_CACHE (0 PublishedAsset reconstructions)
    pub2 = data(client.get(pub_url, params={"release_id": rid2}))
    assert pub2 == pub1
    assert asset_build_calls == first_count

    # Viewer lacking distill:manage shares cached items without receiving evidence_base_sha256
    viewer_h = member(warehouse, "asset_viewer_perf", "knowledge:assets")
    pub_viewer = data(client.get(pub_url, params={"release_id": rid2}, headers=viewer_h))
    assert pub_viewer["evidence_base_sha256"] is None
    assert pub_viewer["items"] == pub1["items"]
    assert asset_build_calls == first_count

    # Historical rid1 misses rid2 cache cleanly
    pub_old = data(client.get(pub_url, params={"release_id": rid1}))
    assert pub_old["release_id"] == rid1 and pub_old["commit_sha"] == sha1
    assert asset_build_calls > first_count


def test_zone_c_cache_isolation_across_engines_and_projects(migrated_settings_factory):
    # Create two separate DB engines and verify cache keys never collide even for same project_id
    def _seed_project(settings):
        admin = seed_admin(settings)
        with TestClient(create_app(settings)) as client:
            h = login_admin(client)
            client.headers.update(h)
            create_project(
                client,
                h,
                project_id="proj_iso",
                name="隔离测试",
                project_type="knowledge_only",
                admin_user_id=admin.user_id,
            )
            label = Path(settings.database_url.removeprefix("sqlite:///")).parent.name
            reviewed(
                client,
                "proj_iso",
                {AIR_ONTOLOGY: BASE.replace("机票 ADP", f"场景_{label}")},
            )
            return data(client.get("/api/v1/knowledge/proj_iso/zone-c/entities/scenarios"))

    s1, _ = migrated_settings_factory(subdir="db1")
    s2, _ = migrated_settings_factory(subdir="db2")
    res1 = _seed_project(s1)
    res2 = _seed_project(s2)
    assert res1["items"]["items"][0]["display_name"] != res2["items"]["items"][0]["display_name"]


def test_zone_c_entities_sql_pagination_and_zero_total_pages(kb):  # noqa: F811
    client, _ = kb
    engine = client.app.state.engine

    # 0-item empty project -> total_pages == 0 for both /entities and /files (P2-14)
    empty_entities = data(client.get("/api/v1/knowledge/proj_kb/zone-c/entities"))
    assert empty_entities["items"]["total"] == 0
    assert empty_entities["items"]["total_pages"] == 0
    empty_files = data(client.get("/api/v1/knowledge/proj_kb/zone-c/files"))
    assert empty_files["items"]["total"] == 0
    assert empty_files["items"]["total_pages"] == 0

    # Seed 15 entities across 3 files directly in DB to test SQL LIMIT/OFFSET & zero YAML load
    now = datetime(2026, 1, 1, tzinfo=UTC)
    with create_session_factory(engine).begin() as db:
        for f_idx in range(3):
            fp = f"knowledge/doc_{f_idx}.md"
            db.add(
                ZoneCFile(
                    file_id=f"file_{f_idx}",
                    project_id="proj_kb",
                    file_path=fp,
                    layer="knowledge",
                    template_version=1,
                    yaml_content=f"# Doc {f_idx}\nbody",
                    content_sha256=f"{f_idx:064x}",
                    commit_sha="sha_1",
                    updated_by="usr_admin",
                    created_at=now,
                    updated_at=now,
                )
            )
        for i in range(15):
            fp = f"knowledge/doc_{i % 3}.md"
            kind = "concept" if i < 10 else "knowledge"
            layer = "ontology" if kind == "concept" else "knowledge"
            payload = {"ref": f"ref:{i:02d}", "name": f"Entity {i:02d}"}
            if kind == "knowledge":
                payload["markdown"] = "# md"
            db.add(
                ZoneCEntity(
                    entity_id=f"ent_{i:02d}",
                    project_id="proj_kb",
                    entity_ref=f"{kind}:item_{i:02d}",
                    entity_kind=kind,
                    sub_type=None,
                    display_name=f"条目 {i:02d}",
                    description=f"desc {i:02d}",
                    file_path=fp,
                    layer=layer,
                    origin="manual",
                    binding_status="not_applicable",
                    payload_json=json.dumps(payload),
                    commit_sha="sha_1",
                    updated_at=now,
                )
            )

    sql_statements: list[str] = []

    def track(conn, cursor, sql, params, context, many):
        sql_statements.append(sql)

    event.listen(engine, "before_cursor_execute", track)
    try:
        page2 = data(
            client.get(
                "/api/v1/knowledge/proj_kb/zone-c/entities",
                params={"entity_kind": "concept", "page": 2, "page_size": 3, "search": "条目"},
            )
        )
        assert page2["items"]["total"] == 10
        assert page2["items"]["total_pages"] == 4
        assert page2["items"]["page"] == 2
        assert [row["entity_ref"] for row in page2["items"]["items"]] == [
            "concept:item_03",
            "concept:item_04",
            "concept:item_05",
        ]

        # Must push LIMIT & OFFSET down to SQL on zone_c_entities and NOT query zone_c_files at all
        entity_selects = [s for s in sql_statements if "zone_c_entities" in s]
        file_selects = [s for s in sql_statements if "zone_c_files" in s]
        assert any("LIMIT" in s.upper() and "OFFSET" in s.upper() for s in entity_selects)
        assert file_selects == []

        # file_path filter pushed to SQL
        sql_statements.clear()
        by_file = data(
            client.get(
                "/api/v1/knowledge/proj_kb/zone-c/entities",
                params={"file_path": "knowledge/doc_0.md", "page": 1, "page_size": 10},
            )
        )
        assert by_file["items"]["total"] == 5

        # Unmatched search -> total == 0 and total_pages == 0
        no_match = data(
            client.get(
                "/api/v1/knowledge/proj_kb/zone-c/entities",
                params={"search": "does_not_exist"},
            )
        )
        assert no_match["items"]["total"] == 0 and no_match["items"]["total_pages"] == 0

        # Out-of-range page (beyond 64-bit integer) does not overflow SQL OFFSET
        huge_page = data(
            client.get(
                "/api/v1/knowledge/proj_kb/zone-c/entities",
                params={"page": 10**25, "page_size": 10},
            )
        )
        assert huge_page["items"]["items"] == []
        assert huge_page["items"]["total"] == 15
    finally:
        event.remove(engine, "before_cursor_execute", track)


def test_zone_c_commits_bounded_pagination(kb):  # noqa: F811
    client, _ = kb
    engine = client.app.state.engine

    # Empty commits -> total=0, total_pages=0, items=[]
    empty = data(client.get("/api/v1/knowledge/proj_kb/zone-c/commits"))
    assert empty["items"] == []
    assert empty["total"] == 0 and empty["total_pages"] == 0

    now = datetime(2026, 1, 1, tzinfo=UTC)
    with create_session_factory(engine).begin() as db:
        for i in range(5):
            db.add(
                ZoneCCommitRun(
                    commit_run_id=f"run_{i:02d}",
                    project_id="proj_kb",
                    proposal_id=f"prop_{i % 2}",
                    revision=i + 1,
                    status="committed",
                    commit_sha=f"{i + 1:040x}",
                    manifest_sha256=f"{i + 1:064x}",
                    file_paths_json="[]",
                    commit_message=f"commit {i}",
                    created_at=now + timedelta(seconds=i),
                    updated_at=now + timedelta(seconds=i),
                )
            )

    sql_statements: list[str] = []

    def track(conn, cursor, sql, params, context, many):
        if "zone_c_commit_runs" in sql:
            sql_statements.append(sql)

    event.listen(engine, "before_cursor_execute", track)
    try:
        p1 = data(
            client.get(
                "/api/v1/knowledge/proj_kb/zone-c/commits",
                params={"page": 1, "page_size": 2},
            )
        )
        assert p1["total"] == 5 and p1["total_pages"] == 3
        assert len(p1["items"]) == 2
        assert [r["commit_run_id"] for r in p1["items"]] == ["run_04", "run_03"]
        assert any("LIMIT" in s.upper() and "OFFSET" in s.upper() for s in sql_statements)

        p3 = data(
            client.get(
                "/api/v1/knowledge/proj_kb/zone-c/commits",
                params={"page": 3, "page_size": 2},
            )
        )
        assert [r["commit_run_id"] for r in p3["items"]] == ["run_00"]

        # Huge page within int32 limit returns empty items cleanly
        far = data(
            client.get(
                "/api/v1/knowledge/proj_kb/zone-c/commits",
                params={"page": 2_147_483_647, "page_size": 50},
            )
        )
        assert far["items"] == [] and far["total"] == 5
    finally:
        event.remove(engine, "before_cursor_execute", track)

    # Validation bounds: page_size > 200 rejected 422
    assert (
        client.get(
            "/api/v1/knowledge/proj_kb/zone-c/commits",
            params={"page_size": 201},
        ).status_code
        == 422
    )

    # proposal_id filter still works
    filtered = data(
        client.get(
            "/api/v1/knowledge/proj_kb/zone-c/commits",
            params={"proposal_id": "prop_0"},
        )
    )
    assert filtered["total"] == 3 and len(filtered["items"]) == 3


def test_mapping_ledger_optional_pagination_slimming_and_batched_joins(warehouse):  # noqa: F811
    from semantica_agent.modules.projects.models import Project

    client, _, factory, _ = warehouse
    batch = prepare(warehouse)
    commit_adp(client, files(tree()))
    url = "/api/v1/knowledge/proj_dw/zone-c/mapping-ledger"

    # 1. Default unpaginated request preserves exact full MappingLedger contract
    full = data(client.get(url))
    assert "page" not in full and "total" not in full
    assert len(full["items"]) > 2
    assert all(item["yaml_content"] for item in full["items"] if item["kind"] != "knowledge")

    # 2. Paginated request returns bounded items + pagination metadata and skips unreturned YAML
    from semantica_agent.modules.semantics.validator import render_canonical_yaml

    with patch(
        "semantica_agent.modules.semantics.ledger.render_canonical_yaml",
        wraps=render_canonical_yaml,
    ) as render_spy:
        paged = data(client.get(url, params={"page": 1, "page_size": 2}))
        assert len(paged["items"]) == 2
        assert paged["page"] == 1 and paged["page_size"] == 2
        assert paged["total"] == len(full["items"])
        assert render_spy.call_count <= 2

    # 3. include_yaml=false slims response dramatically
    slim = data(client.get(url, params={"include_yaml": "false"}))
    assert len(slim["items"]) == len(full["items"])
    assert all(item["yaml_content"] == "" for item in slim["items"])

    # 4. kind filter + out-of-range page
    metrics_only = data(client.get(url, params={"kind": "metric", "page": 1, "page_size": 10}))
    assert metrics_only["total"] >= 1
    assert all(item["kind"] == "metric" for item in metrics_only["items"])

    empty_page = data(client.get(url, params={"kind": "join", "page": 1, "page_size": 10}))
    assert empty_page["items"] == [] and empty_page["total"] == 0 and empty_page["total_pages"] == 0

    # 5. Batched join verification: N joins execute O(1) queries instead of N*3 queries
    engine = client.app.state.engine
    join_queries: list[str] = []

    def track(conn, cursor, sql, params, context, many):
        if "distillation_decisions" in sql or "zone_c_commits" in sql:
            join_queries.append(sql)

    event.listen(engine, "before_cursor_execute", track)
    try:
        with factory() as session:
            proj = session.get(Project, "proj_dw")
            fake_items = {
                "dataset:m.d1": MappingAsset(
                    ref="dataset:m.d1",
                    kind="dataset",
                    name="d1",
                    file_path="semantic_models/m.semantic_model.yaml",
                    yaml_content="",
                    payload={
                        "model": "m",
                        "name": "d1",
                        "source": "hive.air_dw.eligible_orders",
                        "table_ref": "hive.air_dw.eligible_orders",
                        "grain": ["order_no"],
                        "fields": {
                            "order_no": {
                                "name": "order_no",
                                "column": "order_no",
                                "expression": {"sql": "order_no"},
                            }
                        },
                    },
                    dataset="m.d1",
                    table_ref="hive.air_dw.eligible_orders",
                ),
                "field:m.d1.order_no": MappingAsset(
                    ref="field:m.d1.order_no",
                    kind="field",
                    name="order_no",
                    file_path="semantic_models/m.semantic_model.yaml",
                    yaml_content="",
                    payload={
                        "name": "order_no",
                        "column": "order_no",
                        "expression": {"sql": "order_no"},
                    },
                    dataset="m.d1",
                    field="order_no",
                    table_ref="hive.air_dw.eligible_orders",
                    column="order_no",
                ),
                "dataset:m.d2": MappingAsset(
                    ref="dataset:m.d2",
                    kind="dataset",
                    name="d2",
                    file_path="semantic_models/m.semantic_model.yaml",
                    yaml_content="",
                    payload={
                        "model": "m",
                        "name": "d2",
                        "source": "hive.air_dw.eligible_orders",
                        "table_ref": "hive.air_dw.eligible_orders",
                        "grain": ["order_no"],
                        "fields": {
                            "order_no": {
                                "name": "order_no",
                                "column": "order_no",
                                "expression": {"sql": "order_no"},
                            }
                        },
                    },
                    dataset="m.d2",
                    table_ref="hive.air_dw.eligible_orders",
                ),
                "field:m.d2.order_no": MappingAsset(
                    ref="field:m.d2.order_no",
                    kind="field",
                    name="order_no",
                    file_path="semantic_models/m.semantic_model.yaml",
                    yaml_content="",
                    payload={
                        "name": "order_no",
                        "column": "order_no",
                        "expression": {"sql": "order_no"},
                    },
                    dataset="m.d2",
                    field="order_no",
                    table_ref="hive.air_dw.eligible_orders",
                    column="order_no",
                ),
            }
            for j in range(6):
                fake_items[f"join:m__j{j}"] = MappingAsset(
                    ref=f"join:m__j{j}",
                    kind="join",
                    name=f"j{j}",
                    file_path="semantic_models/m.semantic_model.yaml",
                    yaml_content="",
                    payload={
                        "ref": f"join:m__j{j}",
                        "name": f"j{j}",
                        "model": "m",
                        "from": "m.d1",
                        "to": "m.d2",
                        "cardinality": "OneToOne",
                        "is_default_join": j == 0,
                        "join_keys": [{"from": "order_no", "to": "order_no"}],
                        "quality_report_sha256": f"{j + 1:064x}",
                    },
                )
            with patch(
                "semantica_agent.modules.semantics.ledger.build_assets",
                return_value=fake_items,
            ):
                analyze(session, proj, {}, batch["batch_id"], include_yaml=False)
        # Batched O(1): 1 _review_baselines + 1 revoked_digests + 1 approved_by_path = 3,
        # independent of the 6 joins!
        assert len(join_queries) == 3
    finally:
        event.remove(engine, "before_cursor_execute", track)


def test_warehouse_entities_knowledge_refs_and_empty_search_mapping_summary(warehouse):  # noqa: F811
    from test_native_knowledge_topics import BODY, PARA, REF, bind, commit, propose, shared, topic
    from test_native_scenarios_pending import GMV, files

    from semantica_agent.modules.warehouse.models import DtbPullBatch

    client = warehouse[0]
    batch = prepare(warehouse)
    # Create a minimal Zone A span without requiring external dual-model fixture setup
    with warehouse[2]() as db:
        row = db.get(DtbPullBatch, batch["batch_id"])
        assert row is not None
    # Commit shared() docs (metric cites knowledge_refs) + topic() with a mock doc span
    import secrets

    from test_document_migration import _FakeDualModelClient
    from test_document_snapshots import confirm, put_migration_models, stage

    client.app.state.zone_a_migration_client = _FakeDualModelClient()
    data(put_migration_models(client, api_key=secrets.token_urlsafe(30)))
    task = confirm(
        client, client.app.state.settings, stage(client, "结算流程", "proj_dw", "flow.md")
    )
    span = dict(doc_id=task["doc_id"], version_id=task["version_id"], start_line=2, end_line=2)
    commit(client, propose(client, [*files(shared()), topic(BODY)], bind([span], PARA, "p1", REF)))

    # B1: listing & detail keep the metric valid/bound and sql_eligible=True without MD body
    metrics_page = data(
        client.get(
            "/api/v1/knowledge/proj_dw/zone-c/entities",
            params={"entity_kind": "metric", "page": 1, "page_size": 10},
        )
    )
    gmv_summary = next(item for item in metrics_page["items"]["items"] if item["entity_ref"] == GMV)
    assert gmv_summary["binding_status"] == "bound"

    gmv_detail = data(
        client.get(
            "/api/v1/knowledge/proj_dw/zone-c/entities",
            params={"entity_ref": GMV},
        )
    )
    assert gmv_detail["selected_entity"]["binding_status"] == "bound"
    assert gmv_detail["selected_entity"]["sql_eligible"] is True

    # B3: zero-hit search still preserves project-level mapping_summary
    empty_search = data(
        client.get(
            "/api/v1/knowledge/proj_dw/zone-c/entities",
            params={"search": "nonexistent_search_xyz"},
        )
    )
    assert empty_search["items"]["total"] == 0
    assert empty_search["items"]["total_pages"] == 0
    assert empty_search["mapping_summary"] is not None
    assert len(empty_search["mapping_summary"]["datasets"]) >= 1
    assert len(empty_search["mapping_summary"]["bindings"]) >= 1

    # N3: empty binding_status="" does not trigger 0-result filter
    blank_status = data(
        client.get(
            "/api/v1/knowledge/proj_dw/zone-c/entities",
            params={"binding_status": ""},
        )
    )
    assert blank_status["items"]["total"] > 0


def test_warehouse_without_b1_scenario_and_mapping_status_consistency(warehouse):  # noqa: F811
    from test_native_scenarios_pending import ADP, files, tree

    client = warehouse[0]
    commit_adp(client, files(tree()))

    for kind, ref in (("scenario", ADP), ("mapping", "mapping:air.air_order")):
        listed = data(
            client.get(
                "/api/v1/knowledge/proj_dw/zone-c/entities",
                params={"entity_kind": kind, "page": 1, "page_size": 10},
            )
        )
        summary_row = next(r for r in listed["items"]["items"] if r["entity_ref"] == ref)
        detail = data(
            client.get(
                "/api/v1/knowledge/proj_dw/zone-c/entities",
                params={"entity_ref": ref},
            )
        )
        filtered = data(
            client.get(
                "/api/v1/knowledge/proj_dw/zone-c/entities",
                params={"entity_kind": kind, "binding_status": "unverified"},
            )
        )
        assert summary_row["binding_status"] == "unverified"
        assert detail["selected_entity"]["binding_status"] == "unverified"
        assert any(r["entity_ref"] == ref for r in filtered["items"]["items"])


def test_zone_c_entities_unicode_case_search_equivalence(kb):  # noqa: F811
    client, _ = kb
    engine = client.app.state.engine
    now = datetime(2026, 1, 1, tzinfo=UTC)

    entries = [
        ("concept:uni_ete", "Été_夏", "été season"),
        ("concept:uni_temp", "\u212aelvin_Temp", "unit scale"),
        ("concept:un_cty", "\u0130stanbul", "anatola dotted"),
    ]
    with create_session_factory(engine).begin() as db:
        for idx, (ref, name, desc) in enumerate(entries):
            db.add(
                ZoneCEntity(
                    entity_id=f"ent_uni_{idx}",
                    project_id="proj_kb",
                    entity_ref=ref,
                    entity_kind="concept",
                    sub_type=None,
                    display_name=name,
                    description=desc,
                    file_path="ontology/un.ontology.yaml",
                    layer="ontology",
                    origin="manual",
                    binding_status="not_applicable",
                    payload_json=json.dumps({"ref": ref, "name": name}),
                    commit_sha="sha_uni",
                    updated_at=now,
                )
            )

    def refs(search: str) -> list[str]:
        res = data(
            client.get(
                "/api/v1/knowledge/proj_kb/zone-c/entities",
                params={"search": search, "page": 1, "page_size": 20},
            )
        )
        return [r["entity_ref"] for r in res["items"]["items"]]

    assert refs("été") == ["concept:uni_ete"]
    assert refs("Été") == ["concept:uni_ete"]
    assert refs("kelvin") == ["concept:uni_temp"]
    assert refs("\u212aelvin") == ["concept:uni_temp"]
    assert refs("k") == ["concept:uni_temp"]
    assert refs("\u0130") == ["concept:un_cty"]
    assert refs("\u0307") == ["concept:un_cty"]
    assert "concept:un_cty" in refs("i")
    # In Python .lower(), '\u0130stanbul'.lower() == 'i\u0307stanbul', which lacks 'istanbul'
    assert refs("istanbul") == []
    # NUL bytes must never truncate SQLite LIKE patterns into wildcard matches
    assert refs("\x00") == []
    assert refs("\x00x") == []


def test_batched_join_expiry_clock_and_o1_queries(warehouse, monkeypatch):  # noqa: F811
    from semantica_agent.modules.projects.models import Project

    client, _, factory, _ = warehouse
    batch = prepare(warehouse)
    commit_adp(client, files(tree()))
    url = "/api/v1/knowledge/proj_dw/zone-c/mapping-ledger"
    ledger_data = data(client.get(url))
    b_manifest_sha = ledger_data["items"][0]
    assert b_manifest_sha is not None

    root = client.app.state.settings.resolved_zone_a_snapshot_root / "join_quality" / "proj_dw"
    root.mkdir(parents=True, exist_ok=True)
    now = datetime.now(UTC)

    def make_ds(name: str):
        return MappingAsset(
            ref=f"dataset:m.{name}",
            kind="dataset",
            name=name,
            file_path="semantic_models/m.semantic_model.yaml",
            yaml_content="",
            payload={
                "model": "m",
                "name": name,
                "source": "hive.air_dw.eligible_orders",
                "table_ref": "hive.air_dw.eligible_orders",
                "grain": ["order_no"],
                "fields": {
                    "order_no": {
                        "name": "order_no",
                        "column": "order_no",
                        "expression": {"sql": "order_no"},
                    }
                },
            },
            dataset=f"m.{name}",
            table_ref="hive.air_dw.eligible_orders",
        )

    def make_field(name: str):
        return MappingAsset(
            ref=f"field:m.{name}.order_no",
            kind="field",
            name="order_no",
            file_path="semantic_models/m.semantic_model.yaml",
            yaml_content="",
            payload={
                "name": "order_no",
                "column": "order_no",
                "expression": {"sql": "order_no"},
            },
            dataset=f"m.{name}",
            field="order_no",
            table_ref="hive.air_dw.eligible_orders",
            column="order_no",
        )

    def make_items(join_count: int) -> dict[str, MappingAsset]:
        assets: dict[str, MappingAsset] = {}
        for idx in range(join_count + 1):
            ds_name = f"d{idx}"
            assets[f"dataset:m.{ds_name}"] = make_ds(ds_name)
            assets[f"field:m.{ds_name}.order_no"] = make_field(ds_name)
        from semantica_agent.modules.semantics.join_proofs import scope as join_scope_fn
        from semantica_agent.modules.warehouse.models import DtbPullBatch

        with factory() as s:
            batch_row = s.get(DtbPullBatch, batch["batch_id"])
            for j in range(1, join_count + 1):
                ref = f"join:m__j{j}"
                join_asset = MappingAsset(
                    ref=ref,
                    kind="join",
                    name=f"j{j}",
                    file_path="semantic_models/m.semantic_model.yaml",
                    yaml_content="",
                    payload={
                        "ref": ref,
                        "name": f"j{j}",
                        "model": "m",
                        "from": "m.d0",
                        "to": f"m.d{j}",
                        "cardinality": "OneToOne",
                        "is_default_join": True,
                        "join_keys": [{"from": "order_no", "to": "order_no"}],
                    },
                )
                expected_scope = join_scope_fn(batch_row, join_asset, assets)
                report_payload = {
                    "scope": expected_scope,
                    "kind": "full_snapshot",
                    "verified_by": "quality-team",
                    "verified_at": (now - timedelta(seconds=10)).isoformat(),
                    "expires_at": (now + timedelta(days=1)).isoformat(),
                    "left": {
                        "rows": 2,
                        "distinct_keys": 2,
                        "null_keys": 0,
                        "overlapping_intervals": 0,
                    },
                    "right": {
                        "rows": 2,
                        "distinct_keys": 2,
                        "null_keys": 0,
                        "overlapping_intervals": 0,
                    },
                }
                raw = json.dumps(report_payload).encode()
                digest = hashlib.sha256(raw).hexdigest()
                (root / f"{digest}.json").write_bytes(raw)
                (root / f"m__j{j}.active").write_text(digest)
                join_asset.payload["quality_report_sha256"] = digest
                assets[ref] = join_asset
        return assets

    engine = client.app.state.engine
    tracked_queries: list[str] = []

    def track(conn, cursor, sql, params, context, many):
        if any(
            tbl in sql for tbl in ("dtb_pull_batches", "distillation_decisions", "zone_c_commits")
        ):
            tracked_queries.append(sql)

    def run_for(count: int) -> dict[str, MappingAsset]:
        items = make_items(count)
        reviewing = {f"join:m__j{j}" for j in range(1, count + 1)}
        with factory() as session:
            proj = session.get(Project, "proj_dw")
            with patch(
                "semantica_agent.modules.semantics.ledger.build_assets",
                return_value=items,
            ):
                return analyze(
                    session,
                    proj,
                    {},
                    batch["batch_id"],
                    include_yaml=False,
                    reviewing=reviewing,
                )

    event.listen(engine, "before_cursor_execute", track)
    try:
        res2 = run_for(2)
        q2 = len(tracked_queries)
        assert all(res2[f"join:m__j{j}"].sql_eligible for j in (1, 2))

        tracked_queries.clear()
        res5 = run_for(5)
        q5 = len(tracked_queries)
        assert all(res5[f"join:m__j{j}"].sql_eligible for j in range(1, 6))
        # O(1) queries regardless of 2 vs 5 valid default joins (latest_success + revoke_join)
        assert q2 == q5
    finally:
        event.remove(engine, "before_cursor_execute", track)

    # B5: monkeypatching join_proofs.datetime +2 days expires batched join reports too
    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(days=2)

    with monkeypatch.context() as m:
        m.setattr(join_proofs, "datetime", Later)
        expired = run_for(2)
        for j in (1, 2):
            assert expired[f"join:m__j{j}"].status == "unverified"
            assert not expired[f"join:m__j{j}"].sql_eligible
            assert "质量报告未生效或已过期" in expired[f"join:m__j{j}"].issues
