"""From backend run PYTHONPATH=src:tests pytest -qs ../scripts/bench_retrieval.py."""

import json
import os
from datetime import UTC, datetime
from hashlib import sha256
from itertools import count

import pytest
import test_pg_store as store
from bench_common import measure
from semantica_agent.modules.builds.diff import compare
from semantica_agent.modules.builds.views import ReleaseView
from semantica_agent.modules.documents.snapshots import _snapshot_ref
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.retrieval import ranking
from semantica_agent.modules.retrieval.schemas import DebugSearch
from semantica_agent.modules.semantics.dependencies import link_dependencies
from semantica_agent.modules.semantics.git_repo import ZoneCGitAdapter
from semantica_agent.modules.semantics.mapping_types import MappingAsset, build_assets
from semantica_agent.modules.semantics.models import ZoneCEntity, ZoneCFile
from semantica_agent.modules.semantics.validator import load_zone_c
from semantica_agent.modules.warehouse.lineage_parser import build_lineage_graph_view
from semantica_agent.modules.warehouse.models import (
    DtbPullBatch,
    DtbPullConfig,
    ZoneBLineageEdge,
    ZoneBTableSnapshot,
    ZoneBTaskSnapshot,
)
from semantica_agent.modules.warehouse.usecases import (
    compute_next_cron_utc,
    compute_scope_hash,
)
from sqlalchemy import insert
from test_native_knowledge_topics import sources as sources
from test_postgres_projects import pg as pg

sandbox_pg = store.sandbox_pg
warehouse = store.pg_warehouse


def test_compare_same_term_different_scopes():
    project = Project(project_id="kb", project_type="knowledge_only")

    def snapshot(n, revision):
        active = [
            (f"d{i:05d}", f"v{i}_{revision if i < n // 2 else 0}", "0" * 64) for i in range(n)
        ]
        return dict(
            project_id="kb",
            b_version=None,
            scope_hash="same",
            graph=[],
            evidence={},
            quarantine={},
            reviews={},
            a_version=_snapshot_ref("kb", n + revision, active),
            documents={d: dict(version_id=v, snapshot_sha256=h) for d, v, h in active},
            mentions=[
                dict(
                    doc_id=d,
                    normalized_term="订单",
                    mention_id="m" + v,
                    business_domain="机票" if i < n // 2 else "酒店",
                    applicable_scope=f"区域{i % 40}",
                )
                for i, (d, v, _) in enumerate(active)
            ],
        )

    for n in (100, 1000, 2000):
        old, new = snapshot(n, 0), snapshot(n, 1)
        report = measure(f"compare/{n}", lambda a=old, b=new: compare(None, project, a, b))
        assert len(report["affected"]) == n * 3 // 2


def test_dtb_monthly_schedule():
    starts = [datetime(2026, month, 1, 12, tzinfo=UTC) for month in range(1, 9)]
    dates = measure(
        "dtb/monthly/8",
        lambda: [compute_next_cron_utc("0 2 1 * *", "Asia/Shanghai", now=dt) for dt in starts],
    )
    assert [datetime.fromisoformat(d).hour for d in dates] == [18] * len(starts)


def test_git_topics(tmp_path):
    files = [
        (
            f"knowledge/air/item_{i}.md",
            f"# 订单 {i}\n\n" + "累计金额与有效订单。" * 32 + "\n",
        )
        for i in range(1500)
    ]
    roots = (tmp_path / str(i) for i in count())

    def write():
        repo = ZoneCGitAdapter(next(roots))
        sha, _ = repo.commit_files_atomically(files=files, commit_message="Bench", trailers={})
        return repo, sha

    assert measure("git/write/1500", write, result=lambda pair: pair[0].read_tree(pair[1])) == dict(
        files
    )
    repo = ZoneCGitAdapter(tmp_path / "0")
    sha = repo.get_head_sha()
    assert measure("git/read/1500", lambda: repo.read_tree(sha)) == dict(files)
    changes = measure("git/audit/1500", lambda: repo.inspect_head_commit().changed_files)
    assert changes == {p: sha256(data.encode()).hexdigest() for p, data in files}


def test_impact_with_shared_concepts():
    count = 3000
    refs = [f"concept:item_{i}" for i in range(count)]
    items = {
        ref: MappingAsset(
            ref=ref,
            kind="concept",
            name=ref,
            file_path="ontology/demo.yaml",
            yaml_content="",
            payload=dict(relations=[dict(target=refs[i - 1])] if i else []),
        )
        for i, ref in enumerate(refs)
    }
    metric = "metric:total"
    items[metric] = MappingAsset(
        ref=metric,
        kind="metric",
        name="total",
        file_path="semantic/demo.yaml",
        yaml_content="",
        payload=dict(unsupported_dimensions=[refs[-1]]),
    )

    def impact():
        link_dependencies(items)
        return items

    result = measure(
        f"impact/{count}",
        impact,
        result=lambda data: {k: v.model_dump() for k, v in data.items()},
    )
    assert all(result[r]["affected_metrics"] == [metric] for r in refs)
    assert not result[metric]["affected_metrics"]


def test_rank_wide_tables(monkeypatch):
    """Time ranking a fixed PG shortlist only. No database or model calls are timed."""
    count = 5000
    columns = [dict(name=f"c{j}", comment=f"业务字段{j}", type="bigint") for j in range(64)]
    nodes = [
        dict(
            id=f"table:{table(i)}",
            zone="B",
            kind="table",
            sources=[],
            reverse_refs=[],
            payload=dict(table_comment=f"订单{i}", columns=columns),
        )
        for i in range(count)
    ]
    shortlist = {n["id"]: 1.0 / (i + 1) for i, n in enumerate(nodes[:25])}
    monkeypatch.setattr(ranking, "candidates", lambda *args: dict(lexical=shortlist))
    release = ReleaseView("demo", "v1", dict(graph=nodes, chunks=[], mentions=[]))
    request = DebugSearch(query="c63", channels=["lexical"], zones=["B"], rerank_enabled=False)
    result = measure(
        f"rank/{count}/64",
        lambda: ranking.rank(None, None, release, request),
        result=lambda model: model.model_dump(),
    )
    assert [h["ref"] for h in result["hits"]] == list(shortlist)[: request.top_k]


@pytest.mark.skipif(not os.getenv("SEMANTICA_TEST_PG_BIN"), reason="requires isolated PostgreSQL")
@pytest.mark.parametrize("size", [1, 128, 1000])
def test_catalog_rest(pg, size):
    client, admin, _, _, uid = pg
    pid = f"dw_catalog_{size}"
    client.post(
        "/api/v1/projects",
        json=dict(
            id=pid,
            name="Catalog",
            default_dialect="Doris",
            type="warehouse",
            initial_members=[],
        ),
    ).raise_for_status()
    now = datetime(2026, 1, 1, tzinfo=UTC)
    files = []
    for i in range(size):
        title = f"sales{i}"
        body = f"version: 0.3.0.dev0\nname: {title}\nontology:\n"
        for j in range(8):
            body += (
                f"- concept: Item{i}Code{j}\n  type: ValueType\n  extends: [String]\n"
                "  description: 订单业务编号。\n  annotations:\n    semantica:\n"
                f"      schema_version: 1\n      ref: concept:{title}__code{j}\n"
                f"      display_name: 订单编号{i}的第{j}类\n"
            )
        files.append(
            dict(
                project_id=pid,
                file_id=f"file{size}_{i}",
                file_path=f"ontology/{title}.ontology.yaml",
                layer="ontology",
                template_version=1,
                yaml_content=body,
                content_sha256=sha256(body.encode()).hexdigest(),
                commit_sha="a" * 40,
                updated_by=uid,
                updated_at=now,
                created_at=now,
            )
        )
    with admin.begin() as db:
        db.execute(insert(ZoneCFile), files)
    base = f"/api/v1/knowledge/{pid}/zone-c/"

    def data(response):
        return response.raise_for_status().json()["data"]

    page = measure(
        f"rest/catalog/{size}",
        lambda: client.get(base + "files", params={"page": 10 if size > 100 else 1}),
        result=data,
    )
    assert page["items"]["total"] == len(files)
    assert len(page["items"]["items"]) == min(size, 10) and page["selected_file"] is None
    if size == 1000:
        return

    docs = {f["file_path"]: load_zone_c(f["file_path"], f["yaml_content"]) for f in files}
    assets = build_assets(docs, include_yaml=False)
    assert len(assets) == size * 8
    with admin.begin() as db:
        db.execute(
            insert(ZoneCEntity),
            [
                dict(
                    project_id=pid,
                    entity_id=f"e{size}_{i}",
                    entity_ref=a.ref,
                    entity_kind=a.kind,
                    display_name=a.name,
                    description=a.payload["description"],
                    file_path=a.file_path,
                    layer="ontology",
                    origin="manual",
                    binding_status="unbound",
                    commit_sha="a" * 40,
                    payload_json=json.dumps(a.payload, ensure_ascii=False),
                    updated_at=now,
                )
                for i, a in enumerate(assets.values())
            ],
        )

    def cold():
        # Both versions enter with an empty document parse cache. The baseline has none.
        from semantica_agent.modules.semantics import usecases

        if hasattr(usecases, "parse_file"):
            from semantica_agent.modules.semantics.baselines import _parse_file

            _parse_file.cache_clear()

    def request():
        return client.get(base + "entities", params={"entity_ref": next(iter(assets))})

    def validate(response):
        catalog = data(response)
        assert catalog["items"]["total"] == len(assets)
        assert catalog["selected_entity"]["entity_ref"] == next(iter(assets))
        return catalog

    for state, prepare in (("cold", cold), ("warm", None)):
        measure(f"rest/entities/{size}/{state}", request, prepare=prepare, result=validate)
    if size == 1:
        _ledger_history(pg, pid, base, files[0]["commit_sha"], assets)


def _ledger_history(pg, pid, base, head, assets):
    """Fix the catalog and vary the number of published releases for the same commit."""
    from semantica_agent.modules.builds.models import Build, CurrentRelease
    from sqlalchemy.orm import Session
    from test_postgres_projects import _release

    client, admin, _, _, uid = pg
    evidence = {ref: dict(sources=[]) for ref in assets}
    published = 0

    def check(response):
        data = response.raise_for_status().json()["data"]
        assert data["commit_sha"] == head and data["read_only"]
        assert {item["ref"] for item in data["items"]} == assets.keys()
        return data

    for size in (1, 20, 250):
        with Session(admin) as db, db.begin():
            db.get(Project, pid).git_head = head
            for n in range(published, size):
                rid = f"ledger_{n}"
                _release(db, pid, rid, uid)
                db.flush()
                build = db.get(Build, rid)
                build.c_commit = head
                build.manifest = json.dumps(
                    dict(
                        project_id=pid,
                        c_commit=head,
                        evidence=evidence,
                        documents={},
                        a_version=rid,
                    )
                )
                build.published_digest = sha256(build.manifest.encode()).hexdigest()
            db.merge(CurrentRelease(project_id=pid, release_id=rid))
        published = size
        measure(
            f"rest/ledger/releases/{size}",
            lambda: client.get(base + "mapping-ledger"),
            result=check,
        )


@pytest.mark.skipif(not os.getenv("SEMANTICA_TEST_PG_BIN"), reason="requires isolated PostgreSQL")
@pytest.mark.parametrize("size", [1, 100, 1000])
def test_damaged_ledger(pg, size):
    """One missing approval shared by several metrics in a sealed synthetic release."""
    from semantica_agent.modules.builds.impacts import impacts, publication_proofs
    from semantica_agent.modules.builds.models import Build, RuntimeDisable
    from semantica_agent.modules.builds.policy import digest
    from sqlalchemy import delete
    from sqlalchemy.orm import Session
    from test_postgres_projects import _release
    from test_project_pg import BASE, PAYLOAD

    client, owner, _, _, uid = pg
    engine = client.app.state.engine
    pid, rid = f"damage_{size}", f"release_{size}"
    client.post(BASE, json=dict(PAYLOAD, id=pid)).raise_for_status()
    evidence = {f"metric:air__m{i}": dict(sources=[]) for i in range(size)}
    approval = dict(
        proposal_id="shared",
        revision=1,
        evidence_sha256="e",
        source_evidence_sha256="s",
        anchors=[],
    )
    items = [dict(approval, entity_ref=ref) for ref in evidence]
    view = dict(
        project_id=pid, b_version=None, evidence=evidence, evidence_manifest=items, documents={}
    )
    with Session(engine) as db, db.begin():
        _release(db, pid, rid, uid)
        db.flush()
        row = db.get(Build, rid)
        row.manifest = json.dumps(view, sort_keys=True, separators=(",", ":"))
        row.published_digest = digest(row.manifest)

    def reset():
        with owner.begin() as db:
            db.execute(delete(RuntimeDisable).filter_by(project_id=pid))

    def detect():
        with Session(engine) as db, db.begin():
            return impacts(db, view, online_recall=True)

    def read():
        with Session(engine) as db:
            return impacts(db, view, {})

    renewed = [dict(r, revision=2) for r in items]

    def recheck():
        candidate = dict(view, evidence_manifest=renewed, evidence_sha256="renewed")
        with Session(engine) as db:
            publication_proofs(db, view, candidate, {"disabled": {}}, {})
        return candidate["recovery_proofs"]

    data = measure(f"damage/first/{size}", detect, prepare=reset)
    assert data.keys() == evidence.keys()
    for ref, (cause,) in data.items():
        assert cause["ref"] == ref and cause["approvals"] == [["shared", 1]]
        assert cause["cause_code"] == "evidence_damaged" and cause["recovery_basis"] is None
    assert measure(f"damage/persisted/{size}", read) == data
    assert measure(f"damage/repeat/{size}", detect) == data
    proofs = measure(f"damage/renewed/{size}", recheck)
    assert proofs.keys() == {row["id"] for (row,) in data.values()}
    assert all(proof["basis"] == "renewed" for proof in proofs.values())


@pytest.mark.skipif(not os.getenv("SEMANTICA_TEST_PG_BIN"), reason="requires isolated PostgreSQL")
def test_ledger_with_approvals(warehouse, sources, monkeypatch):
    """Repeat a real publication's evidence under different synthetic snapshot IDs."""
    from native_adp_helpers import ZONE, build_release, data, native_files, prepare
    from semantica_agent.modules.builds.models import Build
    from semantica_agent.modules.jobs.models import BackgroundJob
    from semantica_agent.request_budget import ModelBudget
    from sqlalchemy import select
    from test_native_knowledge_topics import REF, bind, commit, propose, topic
    from test_postgres_projects import _release

    client, _, factory, _ = warehouse
    for model in ("qwen-plus", "qwen-max"):
        monkeypatch.setitem(
            client.app.state.settings.platform_model_budgets,
            model,
            ModelBudget(window=32000, output=4096, margin=1024),
        )
    prepare(warehouse)
    span = sources("结算流程")
    commit(client, propose(client, [*native_files(), topic()], bind([span])))
    rid = build_release(client)
    with factory() as db:
        release = db.scalar(select(Build).filter_by(release_id=rid))
        uid = db.get(BackgroundJob, release.job_id).user_id
        view = json.loads(release.manifest)
    assert view["evidence_manifest"] and view["documents"]
    path = ZONE + "/mapping-ledger"
    expected = data(client.get(path))
    assert REF in {item["ref"] for item in expected["items"]}

    def verify(response):
        assert data(response) == expected
        return expected["items"]

    inserted = 1
    for size in (1, 10, 100):
        with factory.begin() as db:
            for n in range(inserted, size):
                job = f"evidence_{n}"
                _release(db, view["project_id"], job, uid)
                db.flush()
                build = db.get(Build, job)
                build.c_commit = view["c_commit"]
                build.manifest = json.dumps(
                    dict(view, a_version=str(n)),
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                )
                build.published_digest = sha256(build.manifest.encode()).hexdigest()
        inserted = size
        measure(f"rest/ledger/approved/{size}", lambda: client.get(path), result=verify)


@pytest.mark.skipif(not os.getenv("SEMANTICA_TEST_PG_BIN"), reason="requires isolated PostgreSQL")
@pytest.mark.parametrize("size", [10, 5000, 30000])
def test_build_history_rest(pg, size):
    """Read the current published manifest and project history, without an index build."""
    from semantica_agent.modules.builds.models import Build, CurrentRelease
    from semantica_agent.modules.jobs.models import BackgroundJob
    from sqlalchemy.orm import Session
    from test_postgres_projects import _release
    from test_project_pg import BASE, PAYLOAD

    client, admin, _, _, uid = pg
    pid, rid = f"kb_builds_{size}", f"{size:032x}"
    client.post(BASE, json=dict(PAYLOAD, id=pid)).raise_for_status()
    ref = "concept:sales__order"
    manifest = json.dumps(
        dict(
            project_id=pid,
            b_version=None,
            documents={},
            evidence={},
            quarantine={},
            chunks=[
                dict(id=f"{ref}:{i}", zone="C", source=ref, text=f"订单金额 {i}")
                for i in range(size)
            ],
        ),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    with Session(admin) as db, db.begin():
        _release(db, pid, rid, uid)
        db.flush()
        build = db.get(Build, rid)
        build.manifest = manifest
        build.published_digest = sha256(manifest.encode()).hexdigest()
        build.chunk_count = build.chunk_total = size
        db.get(BackgroundJob, rid).created_at = datetime(2026, 1, 1, tzinfo=UTC)
        db.add(CurrentRelease(project_id=pid, release_id=rid))

    def check(response):
        data = response.raise_for_status().json()["data"]
        assert data["total"] == 1 and data["items"] == [data["current"]]
        assert data["current"]["release_id"] == rid and data["current"]["chunk_count"] == size
        assert data["impacts_verified"] and not data["impacts"]
        return data

    measure(f"rest/builds/{size}", lambda: client.get(f"/api/v1/builds/{pid}/jobs"), result=check)


@pytest.mark.skipif(not os.getenv("SEMANTICA_TEST_PG_BIN"), reason="requires isolated PostgreSQL")
def test_history_rest(pg):
    client, admin, *_ = pg
    pid = "dw_history"
    client.post(
        "/api/v1/projects",
        json=dict(
            id=pid,
            name="History",
            default_dialect="Doris",
            type="warehouse",
            initial_members=[],
        ),
    ).raise_for_status()
    now = datetime(2026, 1, 1, tzinfo=UTC)
    scope = compute_scope_hash(
        ["hive"],
        settings=client.app.state.settings,
        include_lineage=True,
        sync_dim_index=False,
    )
    common = dict(project_id=pid, created_at=now, updated_at=now, scope_hash=scope)
    payload = json.dumps([{"source": "x" * (128 * 1024)}])
    with admin.begin() as db:
        db.execute(insert(DtbPullConfig), common)
        for start in range(0, 200, 20):
            db.execute(
                insert(DtbPullBatch),
                [
                    dict(
                        **common,
                        batch_id=f"history{i:03d}",
                        trigger_mode="manual",
                        triggered_by_user_id="benchmark",
                        status="polling" if i == 199 else "succeeded",
                        current_stage="poll_tables" if i == 199 else "done",
                        scope_snapshot_json=json.dumps(dict(catalog_whitelist=["hive"])),
                        raw_tasks_json=payload,
                        raw_tables_json=payload,
                        started_at=now,
                        deadline_at=now,
                    )
                    for i in range(start, start + 20)
                ],
            )
    page = measure(
        "rest/history/200",
        lambda: client.get(f"/api/v1/builds/{pid}/dtb-pull", params={"page": 10, "page_size": 10}),
        result=lambda response: response.raise_for_status().json()["data"],
    )
    assert page["total"] == 200
    assert page["active_batch_id"] == "history199"
    assert page["latest_succeeded_batch_id"] == "history198"
    assert [b["batch_id"] for b in page["items"]] == [f"history{i}" for i in range(109, 99, -1)]


N = 3000


def table(i):
    return f"hive.air_dw.t{i}"


def edges():
    for i in range(1, N + 1):
        src, dst = table((i - 1) // 5), table(i)
        for j in range(-1, 12):
            col = f"c{j}" if j >= 0 else None
            yield dict(
                edge_id=f"{i}:{j}",
                snapshot_task_id=f"s{i}",
                statement_index=1,
                edge_level="column" if col else "table",
                evidence_source="sql",
                source_raw_ref=src,
                source_table_fqn=src,
                source_column=col,
                target_raw_ref=dst,
                target_table_fqn=dst,
                target_column=col,
                source_resolution_status="resolved",
                target_resolution_status="resolved",
            )


def test_lineage_graph():
    tasks = {
        f"s{i}": dict(task_identity_key=f"s{i}", output_table_fqn=table(i)) for i in range(1, N + 1)
    }
    rows = [dict(e, task_identity_key=e["snapshot_task_id"]) for e in edges()]
    tables = {table(i): dict(query_policy="queryable") for i in range(N + 1)}
    for column in (None, "c0"):
        graph = measure(
            f"lineage/{column}/5",
            lambda col=column: build_lineage_graph_view(
                root_table_fqn=table(0),
                root_column=col,
                direction="both",
                hops=5,
                edges=rows,
                tasks_by_key=tasks,
                tables_by_fqn=tables,
            ),
        )
        assert len(graph["edges"]) == len(graph["tasks"]) == N


@pytest.mark.skipif(not os.getenv("SEMANTICA_TEST_PG_BIN"), reason="requires isolated PostgreSQL")
def test_lineage_rest(pg):
    client, admin, _, _, uid = pg
    pid = "dw_demo"
    client.post(
        "/api/v1/projects",
        json=dict(
            id=pid,
            name="Bench",
            default_dialect="Doris",
            type="warehouse",
            initial_members=[],
        ),
    ).raise_for_status()
    now = datetime(2026, 1, 1, tzinfo=UTC)
    base = dict(project_id=pid, batch_id="b1", created_at=now)
    columns = json.dumps([dict(column_name=f"c{j}") for j in range(12)])
    with admin.begin() as db:
        db.execute(
            insert(DtbPullBatch),
            dict(
                **base,
                triggered_by_user_id=uid,
                trigger_mode="manual",
                status="succeeded",
                current_stage="done",
                scope_snapshot_json="{}",
                scope_hash="baseline",
                deadline_at=now,
                started_at=now,
                updated_at=now,
            ),
        )
        db.execute(
            insert(ZoneBTableSnapshot),
            [
                dict(
                    **base,
                    snapshot_table_id=f"t{i}",
                    catalog_name="hive",
                    database_name="air_dw",
                    table_name=f"t{i}",
                    table_fqn=table(i),
                    b1_ossie_yaml="x" * 1024,
                    b1_sha256="a" * 64,
                    schema_core_hash="b" * 64,
                    schema_meta_hash="c" * 64,
                    query_policy="queryable",
                    lineage_collected=True,
                    columns_json=columns,
                )
                for i in range(N + 1)
            ],
        )
        db.execute(
            insert(ZoneBTaskSnapshot),
            [
                dict(
                    **base,
                    snapshot_task_id=f"s{i}",
                    task_id=f"k{i}",
                    task_identity_key=f"v1:{i}",
                    output_table_fqn=table(i),
                    raw_static_hash="d" * 64,
                )
                for i in range(1, N + 1)
            ],
        )
        db.execute(insert(ZoneBLineageEdge), [dict(**base, **e) for e in edges()])
    path = f"/api/v1/knowledge/{pid}/zone-b/tables/{table(0)}/lineage-graph"
    for params in (dict(hops=1), dict(hops=5), dict(hops=5, column_name="c0")):
        graph = measure(
            f"rest/{params.get('column_name')}/{params['hops']}",
            lambda query=params: client.get(path, params=query),
            result=lambda response: response.raise_for_status().json()["data"],
        )
        assert len(graph["edges"]) == len(graph["tasks"]) == (5 if params["hops"] == 1 else N)
