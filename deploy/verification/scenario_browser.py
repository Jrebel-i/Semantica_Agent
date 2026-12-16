"""S15.5 synthetic scenario acceptance against a private PostgreSQL server and Uvicorn."""

import os
import secrets
import socket
import subprocess
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import pytest
import test_postgres_projects as sandbox
import uvicorn
import yaml
from fastapi.testclient import TestClient
from playwright.sync_api import expect, sync_playwright
from semantica_agent.app import create_app
from semantica_agent.config import Settings
from sqlalchemy import text
from test_document_snapshots import TEST_KEK, _FakeDualModelClient, publish_version
from test_scenario_catalog import DW, KB, commit, read, seed_reading
from test_scenario_drafts import payload, zone
from test_zone_c_git_commit import _air_docs, _manual_repo

pg = sandbox.pg


@pytest.fixture(scope="module", autouse=True)
def isolated_environment(tmp_path_factory):
    """The module-scoped pg fixture itself starts TestClient during setup."""
    tools = Path(os.environ.get("SEMANTICA_TEST_PG_BIN", ""))
    if not tools.is_absolute() or not all(
        (tools / tool).is_file() and os.access(tools / tool, os.X_OK)
        for tool in ("initdb", "pg_ctl", "psql")
    ):
        pytest.fail(
            "SEMANTICA_TEST_PG_BIN must point to an absolute PostgreSQL bin directory"
        )

    home = tmp_path_factory.mktemp("home")
    with pytest.MonkeyPatch.context() as env:
        for key in list(os.environ):
            if key.upper().startswith(("SEMANTICA_", "GIT_")):
                env.delenv(key)
        env.setenv("SEMANTICA_TEST_PG_BIN", str(tools))
        env.setenv("HOME", str(home))
        env.setenv("XDG_CONFIG_HOME", str(home / ".config"))
        env.setenv("GIT_CONFIG_NOSYSTEM", "1")
        env.setenv("KUBECONFIG", os.devnull)
        env.setitem(Settings.model_config, "env_file", None)
        yield


@contextmanager
def serve(app):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(
            uvicorn.Config(app, log_level="critical", access_log=False, lifespan="off")
        )
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]})
        thread.start()
        try:
            deadline = time.monotonic() + 20
            while not server.started:
                assert thread.is_alive() and time.monotonic() < deadline
                time.sleep(0.02)
            yield "http://127.0.0.1:" + str(sock.getsockname()[1])
        finally:
            server.should_exit = True
            thread.join(10)
            assert not thread.is_alive()


def seed(c, settings, uid):
    c.app.state.zone_a_migration_client = _FakeDualModelClient()
    r = c.put(
        "/api/v1/admin/platform-sk",
        json={
            "base_url": settings.default_litellm_base_url,
            "api_key": secrets.token_hex(20),
            "secret_action": "replace",
            "default_distill_model": "qwen-plus",
            "default_verify_model": "qwen-max",
            "expected_version": 1,
        },
    )
    assert r.status_code == 200, r.json().get("code")
    for pid, kind, name in [
        ("proj_kb", "knowledge_only", "知识库"),
        ("proj_air", "warehouse", "机票"),
        ("proj_empty", "knowledge_only", "空项目"),
    ]:
        r = c.post(
            "/api/v1/projects",
            json={
                "id": pid,
                "name": name,
                "type": kind,
                "initial_members": []
                if kind == "knowledge_only"
                else [{"user_id": uid, "role_id": "user"}],
            },
        )
        assert r.status_code == 201, r.text
    kb = seed_reading(c, settings)
    air = publish_version(c, settings, "ADP 合成场景说明", project_id="proj_air")
    docs = _air_docs()
    path = "semantic/air.yaml"
    doc = yaml.safe_load(docs[path])
    for key, name, formula in [
        ("gmv", "GMV", "SUM(gmv_amount)"),
        ("order_cnt", "单量", "SUM(order_cnt)"),
        ("profit", "利润", "SUM(profit_amount)"),
    ]:
        doc["metrics"].append(
            dict(
                doc["metrics"][1],
                ref="metric:air__" + key,
                display_name=name,
                description="合成 ADP " + name,
                expression={"sql": formula},
            )
        )
    docs[path] = yaml.safe_dump(doc, allow_unicode=True, sort_keys=False)
    path = "mappings/air.mapping.yaml"
    mapping = yaml.safe_load(docs[path])
    for alias in ("gmv_amount", "order_cnt", "profit_amount"):
        mapping["datasets"][0]["fields"][alias] = {"column": alias}
    docs[path] = yaml.safe_dump(mapping, allow_unicode=True, sort_keys=False)
    for path, body in docs.items():
        commit(c, settings, "proj_air", path, body)
    assert read(c, DW)["items"]["total"] == 0
    return air, kb, docs


def test_browser(pg, tmp_path):
    auth, admin, url, member, uid = pg
    settings = Settings(
        platform_model_budgets={
            name: {"window": 32000, "output": 4096, "margin": 1024}
            for name in ("qwen-plus", "qwen-max")
        },
        app_env="test",
        git_sha=subprocess.check_output(
            ["git", "rev-parse", "--short=7", "HEAD"], text=True
        ).strip(),
        default_litellm_base_url="https://offline.invalid/v1",
        approved_litellm_base_urls="https://offline.invalid/v1",
        database_url=url("semantica_runtime"),
        static_dir=Path(os.environ["STATIC"]),
        require_static_dir=True,
        credential_master_keys=TEST_KEK,
        credential_active_key_version="v1",
        zone_c_git_root=tmp_path / "git",
        zone_a_snapshot_root=tmp_path / "snapshots",
    )
    with TestClient(
        create_app(settings), headers={"Authorization": auth.headers["Authorization"]}
    ) as c:
        air, kb, docs = seed(c, settings, uid)
        with admin.connect() as conn:
            print(
                "PG",
                conn.execute(
                    text(
                        "select current_setting('server_version'),version_num from alembic_version"
                    )
                ).one(),
            )
        with serve(c.app) as host, sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            print("Chromium", browser.version)
            try:
                run(browser, host, c, settings, admin, member, uid, air, kb, docs)
            finally:
                browser.close()


def run(browser, host, c, settings, admin, member, uid, air, kb, docs):
    errors = []

    def open_page(w, h, pid):
        page = browser.new_page(viewport={"width": w, "height": h})
        page.set_default_timeout(10000)
        page.on("pageerror", lambda err: errors.append(type(err).__name__))
        page.goto(host + "/")
        page.evaluate(
            "(token)=>localStorage.setItem('semantica_access_token',token)",
            c.headers["Authorization"].split()[1],
        )
        page.goto(host + "/p/" + pid + "/knowledge/semantics?tab=scenarios")
        expect(page.get_by_label("场景目录")).to_be_visible()
        return page

    from test_zone_c_git_commit import _git_count

    repo = _manual_repo(settings)

    def snapshot():
        with admin.connect() as db:
            return (
                _git_count(repo.repo_dir),
                *(
                    db.scalar(
                        text(
                            "select count(*) from "
                            + table
                            + " where project_id='proj_air'"
                            + (
                                " AND kind='s07_build'"
                                if table == "background_jobs"
                                else ""
                            )
                        )
                    )
                    for table in (
                        "background_jobs",
                        "distillation_proposals",
                        "distillation_revisions",
                        "distillation_decisions",
                    )
                ),
            )

    baseline = snapshot()
    original_tree = repo.read_tree(repo.get_head_sha())
    assert set(original_tree) == set(docs)
    trial = payload(c, DW)
    assert c.post(zone(DW) + "/drafts", headers=member, json=trial).status_code == 403
    assert c.get(zone(DW) + "/scenario-editor", headers=member).status_code == 403
    with admin.begin() as db:
        db.execute(
            text("UPDATE iam_users SET role_id='maintainer' WHERE user_id=:uid"),
            {"uid": uid},
        )
        db.execute(
            text(
                "UPDATE project_members SET role_id='maintainer' WHERE project_id='proj_air' AND user_id=:uid"
            ),
            {"uid": uid},
        )
    assert c.get(zone(DW) + "/scenario-editor", headers=member).status_code == 200
    with admin.begin() as db:
        db.execute(
            text(
                "DELETE FROM project_members WHERE user_id=:uid AND project_id='proj_air'"
            ),
            {"uid": uid},
        )
    assert c.post(zone(DW) + "/drafts", headers=member, json=trial).status_code == 403
    assert c.get(DW, headers=member).status_code == 403
    assert snapshot() == baseline
    print("PASS permissions 403, no draft or job")
    p = open_page(1366, 800, "proj_air")
    meta = p.request.get(host + "/build-meta.json").json()
    assert meta["git_sha"] == settings.git_sha
    print("PASS frontend", meta["git_sha"], meta["bundle_hash"])

    def btn(page, name):
        return page.get_by_role("button", name=name, exact=True)

    cat = host + "/p/proj_air/knowledge/semantics?tab=scenarios"

    sizes = ((1366, 800), (390, 844))

    def themed_page(w, h, dark):
        page = open_page(w, h, "proj_air")
        if dark:
            btn(page, "深色").click()
        assert (
            page.locator("html").evaluate("(el)=>el.classList.contains('dark')") == dark
        )
        return page

    def send(page):
        btn(page, "保存场景草稿").press("Enter")
        expect(page.get_by_label("送审预览")).to_be_visible()
        with page.expect_response(lambda r: r.url.endswith("/zone-c/drafts")) as res:
            btn(page, "确认送审").press("Enter")
        return res.value

    def create(page, key, name):
        before = snapshot()
        page.goto(cat)
        btn(page, "新建场景").press("Enter")
        page.get_by_label("场景文件").fill("scenarios/air/" + key + ".yaml")
        page.get_by_label("稳定键").fill("scenario:air__" + key)
        page.get_by_label("场景名称").fill(name)
        page.get_by_label("场景说明").fill("合成场景")
        form = page.get_by_test_id("scenario-editor")
        form.get_by_role("combobox", name="文档").select_option(air["doc_id"])
        btn(page, "添加分组").press("Enter")
        page.get_by_label("分组名称 1").fill("规模")
        for metric in ("order_cnt", "gmv", "profit"):
            form.get_by_role("combobox", name="分组 1 指标").select_option(
                "metric:air__" + metric
            )
            form.get_by_role("combobox", name="概览").select_option(
                "metric:air__" + metric
            )
        btn(page, "上移概览第 2 项").press("Enter")
        btn(page, "YAML").press("Enter")
        raw = page.get_by_label("场景 YAML")
        expect(raw).to_be_visible()
        valid = raw.input_value()
        assert (
            yaml.safe_load(valid)["scenarios"][0]["overview_metrics"][0]
            == "metric:air__gmv"
        )
        for changes, field in [
            ({"overview_metrics": ["metric:air__net_sales_amt"]}, "overview_metrics"),
            ({"document_refs": [{"doc_id": kb["doc_id"]}]}, "document_refs"),
            ({"concept_refs": ["concept:air__missing"]}, "concept_refs"),
        ]:
            doc = yaml.safe_load(valid)
            doc["scenarios"][0].update(changes)
            bad = yaml.safe_dump(doc, allow_unicode=True)
            raw.fill(bad)
            btn(page, "表单").press("Enter")
            expect(form.get_by_role("alert")).to_contain_text(field)
            expect(raw).to_have_value(bad)
        assert snapshot() == before
        raw.fill(valid.replace("合成场景", "已核对合成场景"))
        btn(page, "表单").press("Enter")
        expect(page.get_by_label("场景说明")).to_have_value("已核对合成场景")
        res = send(page)
        assert res.status == 201, res.status
        saved = res.json()["data"]
        expect(form).to_contain_text("待人工审校")
        print("PASS created", key, saved["revision"])
        return saved["proposal_id"]

    def review(page, proposal):
        page.goto(host + "/p/proj_air/distillation/all")
        page.get_by_test_id("select-distill-source-filter").select_option("manual")
        page.get_by_test_id("distill-item-" + proposal).click()

    prop = create(p, "adp", "机票 ADP")
    url = "/api/v1/distillation/proj_air/items/" + prop
    from test_scenario_review import decision

    superseded = decision(read(c, url))
    review(p, prop)
    p.get_by_test_id("distill-review-comment").fill("请补充场景说明")
    p.get_by_test_id("btn-distill-reject").press("Enter")
    p.get_by_test_id("btn-distill-reopen").press("Enter")
    expect(p.get_by_test_id("btn-distill-approve")).to_be_visible()
    p.goto(cat)
    p.get_by_role("button", name="继续草稿").press("Enter")
    # Open every editor before the accepted revision changes the shared draft.
    editors = []
    for w, h in sizes:
        for dark in (False, True):
            stale = themed_page(w, h, dark)
            stale.get_by_role("button", name="继续草稿").press("Enter")
            local = f"保留本地修订 {w}×{h} {'深色' if dark else '浅色'}"
            stale.get_by_label("场景说明").fill(local)
            editors.append((stale, w, h, dark, local))
    p.get_by_label("场景说明").fill("修订补充")
    res = send(p)
    assert res.status == 201, res.status
    print("PASS revised", res.json()["data"]["revision"])
    after_revision = snapshot()
    for stale, w, h, dark, local in editors:
        assert send(stale).status == 409
        expect(stale.get_by_label("场景说明")).to_have_value(local)
        editor = stale.get_by_test_id("scenario-editor")
        expect(editor).to_contain_text("修订补充")
        assert editor.evaluate("(el)=>el.scrollWidth<=el.clientWidth+1")
        assert snapshot() == after_revision
        print("PASS conflict 409, local and server text retained", w, h, dark)
        stale.close()
    assert c.post(url + "/decide", json=superseded).status_code == 409
    assert snapshot() == after_revision
    print("PASS revision conflict preserved; stale decision rejected")
    review(p, prop)
    p.get_by_test_id("btn-distill-approve").press("Enter")
    p.get_by_test_id("btn-commit-approved-revision").press("Enter")
    expect(p.get_by_test_id("committed-git-sha")).to_be_visible()
    expect(p.get_by_label("交付进度")).to_contain_text("pending_dispatch")
    p.goto(cat)
    p.reload()
    p.get_by_role("button", name="机票 ADP").first.press("Enter")
    expect(p.get_by_label("场景目录")).to_contain_text("修订补充")
    assert not errors, errors
    print("PASS read after approval")
    assert [d["action"] for d in read(c, url)["decisions"]] == [
        "reject",
        "reopen",
        "approve",
    ]
    assert snapshot() == (baseline[0] + 1, baseline[1] + 1, 1, 3, 3)
    print("PASS counts", baseline, snapshot())
    target = create(p, "market", "机票大盘")
    review(p, target)
    p.get_by_test_id("btn-distill-approve").press("Enter")
    expect(p.get_by_test_id("btn-commit-approved-revision")).to_be_visible()
    before = snapshot()
    args = {"proposal_id": target, "revision": 1}
    from test_zone_c_git_commit import (
        CommitApprovedRevisionInput,
        commit_approved_revision,
        resolve_authenticated_session,
    )

    engine = c.app.state.engine
    actor = resolve_authenticated_session(
        engine, settings, c.headers["Authorization"].split()[1]
    )

    def after_git_commit(sha):
        raise RuntimeError("interrupted")

    with pytest.raises(RuntimeError, match="interrupted"):
        commit_approved_revision(
            engine,
            "proj_air",
            CommitApprovedRevisionInput(**args),
            actor=actor,
            request_id="s15-recover",
            zone_c_git_root=settings.resolved_zone_c_git_root,
            after_git_commit_hook=after_git_commit,
        )
    sha = repo.get_head_sha()
    assert snapshot()[:2] == (before[0] + 1, before[1])
    recovered = c.post(zone(DW) + "/commits/reconcile", json=args)
    assert recovered.status_code == 200, recovered.status_code
    body = recovered.json()["data"]
    assert body["recovered_from_git"] and body["commit_sha"] == sha
    assert (
        c.post(zone(DW) + "/commits", json=args).json()["data"]["build_job_id"]
        == body["build_job_id"]
    )
    assert snapshot()[:2] == (before[0] + 1, before[1] + 1), (before, snapshot())
    p.reload()
    p.goto(cat)
    expect(p.get_by_label("场景目录")).to_contain_text("机票大盘")
    index = read(c, DW, target_ref="metric:air__gmv")
    assert index["items"]["total"] == 2
    assert index["commit_sha"] == sha
    for doc in index["items"]["items"]:
        assert [m["ref"] for m in doc["overview"]] == [
            "metric:air__gmv",
            "metric:air__order_cnt",
            "metric:air__profit",
        ]
    tree = repo.read_tree(sha)
    assert all(tree[k] == v for k, v in original_tree.items())
    assert (
        sum(
            m["ref"] == "metric:air__gmv"
            for m in yaml.safe_load(tree["semantic/air.yaml"])["metrics"]
        )
        == 1
    )
    print("PASS reconcile, one job, two GMV references, source unchanged")
    assert c.get(KB, params={"commit_sha": sha}).status_code == 404
    assert read(c, KB, target_ref="metric:air__gmv")["items"]["total"] == 0
    denied = c.get(zone(KB) + "/scenario-editor", params={"proposal_id": prop})
    assert denied.status_code in (403, 404, 409) and "修订补充" not in denied.text
    print("PASS cross-project revision", denied.status_code)
    p.close()
    persisted = snapshot()
    for w, h in sizes:
        for dark in (False, True):
            page = themed_page(w, h, dark)
            entry = page.get_by_role("button", name="机票 ADP").first
            entry.press("Enter")
            original = page.get_by_role("button", name="orders.md")
            original.press("Enter")
            expect(page.locator("pre")).to_contain_text("ADP 合成场景说明")
            expect(page.get_by_label("场景目录")).to_contain_text(air["version_id"])
            btn(page, "返回场景").press("Enter")
            expect(original).to_be_focused()
            btn(page, "编辑场景").press("Enter")
            title = page.get_by_label("场景名称")
            title.fill("机票 ADP" + "业务" * 22)
            btn(page, "YAML").press("Enter")
            raw = page.get_by_label("场景 YAML")
            expect(raw).to_be_visible()
            previous = raw.input_value()
            raw.fill(previous + "\n---\n{}")
            btn(page, "表单").press("Enter")
            expect(
                page.get_by_test_id("scenario-editor").get_by_role("alert")
            ).to_be_visible()
            expect(raw).to_have_value(previous + "\n---\n{}")
            raw.fill(previous)
            btn(page, "表单").press("Enter")
            expect(title).to_have_value("机票 ADP" + "业务" * 22)
            assert page.get_by_test_id("scenario-editor").evaluate(
                "(el)=>el.scrollWidth<=el.clientWidth+1"
            )
            page.once("dialog", lambda d: d.accept())
            page.keyboard.press("Escape")
            expect(btn(page, "编辑场景")).to_be_focused()
            btn(page, "返回列表").press("Enter")
            expect(entry).to_be_focused()
            assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
            page.goto(host + "/p/proj_kb/knowledge/semantics?tab=scenarios")
            page.get_by_role("button", name="机票 ADP").first.press("Enter")
            expect(page.get_by_label("场景目录")).not_to_contain_text("机票大盘")
            page.get_by_role("button", name="航司二字码").press("Enter")
            expect(page.get_by_label("场景目录")).not_to_contain_text("同版映射物理表")
            btn(page, "返回场景").press("Enter")
            expect(page.get_by_role("button", name="航司二字码")).to_be_focused()
            assert not page.get_by_test_id("warehouse-binding-detail").count()
            page.goto(host + "/p/proj_empty/knowledge/semantics?tab=scenarios")
            expect(page.get_by_label("场景目录")).to_contain_text(
                "当前版本暂无业务场景"
            )
            print("PASS browser", w, h, dark)
            page.close()
    assert not errors, errors
    assert snapshot() == persisted
    with admin.connect() as db:
        empty = db.execute(
            text(
                "SELECT storage_backend,status,release_id FROM projects "
                "LEFT JOIN knowledge_current USING(project_id) WHERE project_id='proj_empty'"
            )
        ).one()
        assert tuple(empty) == ("postgresql", "active", None)
    print("PASS state unchanged", persisted, "empty project remains unpublished")
