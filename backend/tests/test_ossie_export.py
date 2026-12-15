"""S06.4 export contract via authenticated API and release-bound ZIP."""

from test_document_snapshots import kb as kb
from test_zone_b_publication import warehouse as warehouse

URL = "/api/v1/knowledge/proj_dw/export/ossie"


def _publish(client, pid):
    from semantica_agent.modules.jobs.usecases import run_claimed_job

    state = client.app.state
    job = client.post(
        f"/api/v1/builds/{pid}/jobs", json={"mode": "full", "trigger_reason": "导出验收"}
    ).json()["data"]["job_id"]
    assert run_claimed_job(state.engine, job, settings=state.settings) == "succeeded"


def test_no_release_no_export(warehouse):
    client, *_ = warehouse
    response = client.get(URL)
    assert response.status_code == 404
    assert response.json()["code"] == "RELEASE_NOT_FOUND"


def test_export_only_verified_release(warehouse, monkeypatch, tmp_path):
    import json
    from io import BytesIO
    from zipfile import ZipFile

    import yaml
    from test_build_sources import prepare_warehouse

    client, *_ = warehouse
    batch = prepare_warehouse(warehouse)
    assert client.get(URL).status_code == 404
    _publish(client, "proj_dw")
    preview = client.get(URL, params={"preview": True})
    assert preview.status_code == 200, preview.text
    report = preview.json()["data"]
    assert report["compatible"] and report["b_version"] == batch["batch_id"]
    assert report["datasets"] == 3 and report["fields"] == 14
    assert report["relationships"] == 0 and report["metrics"] == 0
    assert report["target_version"] == "0.3.0.dev0"
    assert report["scope"] == ["hive"]
    res = client.get(URL, params={"release_id": report["release_id"]})
    assert res.status_code == 200 and res.headers["content-type"] == "application/zip"
    assert res.headers["cache-control"] == "no-store"
    with ZipFile(BytesIO(res.content)) as z:
        import hashlib

        assert hashlib.sha256(z.read("model.ossie.yaml")).hexdigest() == report["model_sha256"]
        assert sorted(z.namelist()) == ["model.ossie.yaml", "report.json"]
        assert json.loads(z.read("report.json")) == report
        model = yaml.safe_load(z.read("model.ossie.yaml"))
        sales = next(ds for ds in model["datasets"] if ds["name"] == "sales")
        assert sales["source"] == "hive.air_dw.dws_air_ticket_sales_1d"
        assert next(f for f in sales["fields"] if f["name"] == "net_amount")["expression"] == {
            "sql": "net_sales_amt"
        }
        assert "metrics" not in sales and "relationships" not in model
        assert "approval_policy" not in str(model)
    by_ref = {}
    for issue in report["issues"]:
        by_ref.setdefault(issue["ref"], []).append(issue["reason"])
    loss = by_ref["metric:air__net_sales_amt"]
    assert sum("supported_dimensions" in item for item in loss) == 3
    assert any("required_filters[0]" in item for item in loss)
    assert any("partition_alignment" in item for item in by_ref["join:air__ticket_terminal"])
    assert any("filter_predicate" in item for item in by_ref["binding:air__sales_android"])
    wrong = client.get(URL, params={"release_id": "other"})
    assert wrong.status_code == 409 and wrong.json()["code"] == "RELEASE_CHANGED"
    from semantica_agent._vendor.ossie.validation import validate

    monkeypatch.setattr(validate, "__file__", str(tmp_path / "validation" / "validate.py"))
    assert client.get(URL).status_code == 503


def test_portable_metric_appears_only_after_release(warehouse):
    from io import BytesIO
    from zipfile import ZipFile

    import yaml
    from test_build_sources import prepare_warehouse

    from semantica_agent.modules.projects.models import Project
    from semantica_agent.modules.semantics.usecases import commit_zone_c_file_baseline

    client, _, factory, _ = warehouse
    state = client.app.state
    prepare_warehouse(warehouse)
    with factory() as session:
        uid = session.get(Project, "proj_dw").created_by

    def publish():
        _publish(client, "proj_dw")
        return client.get(URL, params={"preview": True}).json()["data"]

    old = publish()
    with ZipFile(BytesIO(client.get(URL).content)) as first:
        previous = yaml.safe_load(first.read("model.ossie.yaml"))

    def metric(name):
        return {
            "ref": "metric:test__" + name,
            "display_name": name,
            "description": "批准的指标",
            "origin": "manual",
            "approval_policy": "manual_required",
            "scope": "dataset",
            "dataset": "sales",
            "expression": {"sql": "SUM(issued)"},
        }

    def doc(name):
        return yaml.safe_dump(
            {
                "layer": "semantic",
                "template_version": 2,
                "metrics": [{**metric(name), "ai_context": {"examples": ["PRIVATE_EXAMPLE"]}}],
            }
        )

    draft = client.post(
        "/api/v1/knowledge/proj_dw/zone-c/drafts",
        json={
            "operation": "create",
            "file_path": "semantic/draft.yaml",
            "yaml_content": doc("unapproved"),
            "commit_message": "draft",
        },
    )
    assert draft.status_code == 201, draft.text
    commit_zone_c_file_baseline(
        state.engine,
        "proj_dw",
        file_path="semantic/portable.yaml",
        yaml_content=yaml.safe_dump(
            {
                "layer": "semantic",
                "template_version": 2,
                "metrics": [
                    *yaml.safe_load(doc("portable"))["metrics"],
                    metric("issued"),
                    {
                        "ref": "metric:test__ratio",
                        "display_name": "比例",
                        "description": "派生",
                        "origin": "manual",
                        "approval_policy": "manual_required",
                        "scope": "derived",
                        "depends_on_metrics": ["metric:test__issued"],
                        "expression": {"sql": "AGG(sales.issued)"},
                    },
                ],
            }
        ),
        actor_user_id=uid,
        zone_c_git_root=state.settings.resolved_zone_c_git_root,
    )
    assert client.get(URL, params={"preview": True}).json()["data"] == old
    with ZipFile(BytesIO(client.get(URL).content)) as waiting:
        assert yaml.safe_load(waiting.read("model.ossie.yaml")) == previous
    new = publish()
    assert new["metrics"] == 1
    assert any(i["ref"] == "metric:test__issued" and "冲突" in i["reason"] for i in new["issues"])
    assert any(i["ref"] == "metric:test__ratio" and "依赖" in i["reason"] for i in new["issues"])
    assert new["release_id"] != old["release_id"]
    assert client.get(URL, params={"release_id": old["release_id"]}).status_code == 409
    with ZipFile(BytesIO(client.get(URL).content)) as z:
        for path in z.namelist():
            assert b"PRIVATE_EXAMPLE" not in z.read(path) and b"unapproved" not in z.read(path)
        model = yaml.safe_load(z.read("model.ossie.yaml"))
        assert (
            next(ds for ds in model["datasets"] if ds["name"] == "sales")["metrics"][0]["name"]
            == "portable"
        )

        sales = next(ds for ds in model["datasets"] if ds["name"] == "sales")
        assert len(sales.pop("metrics")) == 1
        assert model == previous


def test_approved_relation_uses_declared_logical_keys_and_rejects_missing_keys(warehouse):
    import pytest
    import yaml
    from test_build_sources import compile_project, prepare_warehouse

    from semantica_agent.core.errors import AppError
    from semantica_agent.modules.builds.views import ReleaseView
    from semantica_agent.modules.semantics.ossie import convert, validate_model

    client, *_ = warehouse
    prepare_warehouse(warehouse)
    manifest = compile_project(client, "proj_dw")
    # Inject the proof S05 cannot provide yet into a real compiled candidate.
    ref = "join:air__ticket_terminal"
    proof = manifest["evidence"][ref]
    proof["sql_eligible"] = True
    proof["status"] = "valid"
    del manifest["quarantine"][ref]
    manifest["graph"].append({"zone": "C", "id": ref, "kind": "join", **proof})
    view = ReleaseView("proj_dw", "version", manifest)
    report, content = convert(view)
    assert report.relationships == 1
    model = yaml.safe_load(content)
    link = model["relationships"][0]
    assert link["from_columns"] == link["to_columns"] == ["terminal_id", "day_num"]
    for key, bad in (
        ("to", "missing"),
        ("from_columns", ["sales_physical"]),
        ("to_columns", ["terminal_id"]),
    ):
        with pytest.raises(AppError) as error:
            validate_model({**model, "relationships": [{**link, key: bad}]})
        assert error.value.code == "OSSIE_MODEL_INVALID"
    with pytest.raises(AppError):
        validate_model({**model, "datasets": model["datasets"] * 2})


def test_project_boundaries(warehouse):
    from test_zone_c_git_commit import _seed_user_headers

    from semantica_agent.modules.projects.models import Project

    client, _, factory, _ = warehouse
    outsider = _seed_user_headers(
        client.app.state.settings, user_id="usr_other", username="outsider", role_id="user"
    )
    for suffix in ("", "?preview=true"):
        assert client.get(URL + suffix, headers=outsider).status_code == 403
    original = client.headers.pop("Authorization")
    for suffix in ("", "?preview=true"):
        for value in (None, "", "null", "Basic invalid", "Bearer ", "Bearer null"):
            headers = {} if value is None else {"Authorization": value}
            assert client.get(URL + suffix, headers=headers).status_code == 401
    client.headers.update({"Authorization": original})
    with factory.begin() as s:
        s.get(Project, "proj_dw").status = "archived"
    assert client.get(URL).status_code == 409


def test_knowledge_only_has_no_export(kb):
    client, _ = kb
    assert client.get(URL.replace("proj_dw", "proj_kb")).json()["code"] == "WAREHOUSE_REQUIRED"


def test_second_project_without_mapping_exports_only_its_own_report(warehouse):
    import json
    import secrets
    from io import BytesIO
    from zipfile import ZipFile

    from sqlalchemy import select
    from test_build_sources import prepare_warehouse
    from test_zone_b_publication import CONFIG

    from semantica_agent.modules.builds.models import Build, CurrentRelease
    from semantica_agent.modules.projects.models import Project
    from semantica_agent.modules.warehouse.models import DtbPullBatch, ZoneBTableSnapshot
    from semantica_agent.modules.warehouse.snapshot_store import publish

    client, _, factory, root = warehouse
    prepare_warehouse(warehouse)
    _publish(client, "proj_dw")
    assert (
        client.post(
            "/api/v1/projects",
            json={
                "id": "proj_other",
                "name": "另一数仓",
                "type": "warehouse",
                "default_dialect": "Doris",
                "initial_members": [],
            },
        ).status_code
        == 201
    )
    assert client.put(
        "/api/v1/projects/proj_other/credentials/dtb-pull-key",
        json={"pull_key": secrets.token_urlsafe(30)},
    ).is_success
    base = "/api/v1/builds/proj_other/dtb-pull"
    assert client.put(base + "/config", json=CONFIG).is_success
    batch = client.post(base + "/trigger").json()["data"]["batch_id"]
    with factory() as session:
        row = session.get(DtbPullBatch, batch)
        tables = list(
            session.scalars(select(ZoneBTableSnapshot).where(ZoneBTableSnapshot.batch_id == batch))
        )
        publish(root, json.loads(row.manifest_json), tables)
    assert client.post(base + "/batches/" + batch + "/confirm-import").is_success
    _publish(client, "proj_other")

    def versions():
        with factory() as session:
            return (
                list(
                    session.execute(
                        select(Project.project_id, Project.git_head).order_by(Project.project_id)
                    )
                ),
                list(
                    session.execute(
                        select(CurrentRelease.project_id, CurrentRelease.release_id).order_by(
                            CurrentRelease.project_id
                        )
                    )
                ),
                list(session.execute(select(Build.job_id, Build.stage).order_by(Build.job_id))),
            )

    before = versions()
    other = URL.replace("proj_dw", "proj_other")
    current = client.get(URL, params={"preview": True}).json()["data"]
    assert client.get(other, params={"release_id": current["release_id"]}).status_code == 409
    content = client.get(other)
    with ZipFile(BytesIO(content.content)) as bundle:
        assert bundle.namelist() == ["report.json"]
        report = json.loads(bundle.read("report.json"))
        assert report["project_id"] == "proj_other" and report["datasets"] == 0
        assert not report["compatible"] and report["model_sha256"] is None
        assert "air__" not in str(report)
    assert versions() == before
