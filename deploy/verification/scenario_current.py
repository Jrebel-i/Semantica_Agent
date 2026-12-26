"""Exercise native ontology scenarios on a private PostgreSQL server through Chromium."""

import json
import os
from itertools import product
from pathlib import Path

import yaml
from fastapi.testclient import TestClient
from native_adp_helpers import data
from native_air import air_docs, reviewed
from playwright.sync_api import expect, sync_playwright
from semantica_agent.app import create_app
from sqlalchemy import text
from test_postgres_projects import pg as pg
from test_scenario_catalog import ADP, KB, MARKET, PATH, RATIO, SALES, read, scenes
from test_scenario_drafts import payload, zone
from test_scenario_review import DW, decision
from test_scenarios import state
from test_zone_c_git_commit import _git_count, _interrupt_commit, _manual_repo

from deploy.verification.scenario_environment import isolated_environment as isolated_environment
from deploy.verification.scenario_environment import serve


def send(editor, page):
    editor.get_by_role("button", name="保存场景草稿").press("Enter")
    preview = editor.get_by_label("送审预览")
    expect(preview).to_contain_text(PATH)
    with page.expect_response(lambda r: r.url.endswith("/zone-c/drafts")) as response:
        editor.get_by_role("button", name="确认送审").press("Enter")
    return response.value


def appearances(page):
    for (width, height), dark in product([(1366, 800), (390, 844)], (False, True)):
        page.set_viewport_size(dict(width=width, height=height))
        theme = "document.documentElement.classList.contains('dark')"
        if page.evaluate(theme) != dark:
            page.get_by_role("button", name="深色" if dark else "浅色", exact=True).click()
            page.wait_for_function(theme if dark else "!" + theme)
        yield f"{width}×{height} {'深色' if dark else '浅色'}"


def check_knowledge(page, host, client, member):
    for project, name in [("proj_kb", "知识库"), ("proj_empty", "空目录")]:
        data(
            client.post(
                "/api/v1/projects",
                json=dict(id=project, name=name, type="knowledge_only", initial_members=[]),
            )
        )
    doc = yaml.safe_load(scenes(count=2))
    doc["annotations"]["semantica"]["scenarios"][0]["concept_refs"] = ["concept:air__carrier_code"]
    source = yaml.safe_dump(doc, allow_unicode=True, sort_keys=False)
    base = reviewed(client, "proj_kb", {PATH: source})["commit_sha"]
    assert read(client, KB, target_ref=SALES)["items"]["total"] == 2
    assert read(client, KB.replace("proj_kb", "proj_empty"))["items"]["total"] == 0
    before = state(client)
    drafts = zone(KB) + "/drafts"
    edit = payload(client, KB, "update", source.replace("机票业务", "并行修改"))
    assert client.get(KB, headers=member).status_code == 403
    assert client.post(drafts, json=edit, headers=member).status_code == 403

    page.goto(host + "/")
    page.evaluate(
        "(token) => localStorage.setItem('semantica_access_token', token)",
        client.headers["authorization"].split()[1],
    )
    page.goto(host + "/p/proj_kb/knowledge/semantics?tab=scenarios")
    catalog = page.get_by_label("场景目录")
    card = catalog.get_by_role("button", name="机票 ADP")
    metric = catalog.get_by_role("button", name="机票净销售额").first
    editor = page.get_by_test_id("scenario-editor")
    edit_button = catalog.get_by_role("button", name="编辑场景")
    concept = catalog.get_by_role("button", name="航司二字码")
    expect(catalog).to_be_visible()
    for appearance in appearances(page):
        card.press("Enter")
        for asset in (metric, concept):
            asset.press("Enter")
            if asset is metric:
                expect(catalog).to_contain_text("待绑定，不能取数")
            expect(catalog).not_to_contain_text("同版映射物理表")
            assert not page.get_by_test_id("warehouse-binding-detail").count()
            catalog.get_by_role("button", name="返回场景").press("Enter")
            expect(asset).to_be_focused()
        edit_button.press("Enter")
        title = editor.get_by_label("场景名称")
        long_name = "机票 ADP" + "业务" * 22
        title.fill(long_name)
        editor.get_by_role("button", name="YAML").press("Enter")
        expect(editor.get_by_label("场景 YAML")).to_be_visible()
        editor.get_by_role("button", name="表单").press("Enter")
        expect(title).to_have_value(long_name)
        assert editor.evaluate("(el) => el.scrollWidth <= el.clientWidth + 1"), appearance
        page.once("dialog", lambda dialog: dialog.accept())
        page.keyboard.press("Escape")
        expect(edit_button).to_be_focused()
        catalog.get_by_role("button", name="返回列表").press("Enter")
        expect(card).to_be_focused()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), appearance
    card.press("Enter")
    edit_button.press("Enter")
    expect(editor.get_by_label("所属本体")).to_have_value(PATH)
    expect(editor.get_by_label("稳定键")).to_have_value(ADP)
    description = editor.get_by_label("场景说明")
    description.fill("初稿")
    editor.get_by_role("button", name="YAML").press("Enter")
    field = editor.get_by_label("场景 YAML")
    valid = field.input_value()
    assert yaml.safe_load(valid) == yaml.safe_load(source.replace("机票业务", "初稿"))
    for invalid in [valid.replace("全量成交", "误改兄弟场景"), valid + "\n---\n{}"]:
        field.fill(invalid)
        editor.get_by_role("button", name="表单").press("Enter")
        expect(editor.get_by_role("alert")).to_be_visible()
        expect(field).to_have_value(invalid)
    assert state(client) == before
    field.fill(valid)
    editor.get_by_role("button", name="表单").press("Enter")
    expect(description).to_have_value("初稿")
    first = send(editor, page)
    assert first.status == 201
    saved = first.json()["data"]
    expect(editor).to_contain_text("修订 1 · 待人工审校")
    proposal = saved["proposal_id"]
    page.keyboard.press("Escape")
    expect(edit_button).to_be_focused()
    for revision, appearance in enumerate(appearances(page), 1):
        catalog.get_by_role("button", name="继续草稿").press("Enter")
        local = "我的未保存内容 " + appearance
        current = "并行修改 " + appearance
        description.fill(local)
        edit.update(
            proposal_id=proposal,
            expected_revision=revision,
            yaml_content=source.replace("机票业务", current),
        )
        assert data(client.post(drafts, json=edit))["revision"] == revision + 1
        assert send(editor, page).status == 409
        expect(editor.locator("pre").first).to_contain_text(local)
        expect(editor.locator("pre").last).to_contain_text(current)
        expect(description).to_have_value(local)
        assert editor.evaluate("(el) => el.scrollWidth <= el.clientWidth + 1")
        page.once("dialog", lambda dialog: dialog.accept())
        editor.get_by_role("button", name="重载最新修订").press("Enter")
        expect(description).to_have_value(current)
        page.keyboard.press("Escape")
        expect(editor).not_to_be_visible()
    assert state(client)[1:] == before[1:]

    item = "/api/v1/distillation/proj_kb/items/" + proposal
    latest = read(client, item)
    assert latest["current_revision"] == 5
    data(client.post(item + "/decide", json=decision(latest)))
    commit = dict(proposal_id=proposal, revision=latest["current_revision"])
    result = data(client.post(zone(KB) + "/commits", json=commit))
    assert result["commit_sha"] != base
    assert current in str(read(client, KB, scenario_ref=ADP))
    assert "机票业务" in str(read(client, KB, scenario_ref=ADP, commit_sha=base))
    assert read(client, KB, target_ref=SALES)["items"]["total"] == 2
    page.reload()
    expect(card).to_contain_text(current)


def check_warehouse(page, host, client, admin, member, uid):
    """Review a grouped scenario and recover a second one after a real interrupted Git write."""
    settings = client.app.state.settings
    data(
        client.post(
            "/api/v1/projects",
            json=dict(
                id="proj_air",
                type="warehouse",
                name="机票",
                initial_members=[dict(user_id=uid, role_id="user")],
            ),
        )
    )
    reviewed(client, "proj_air", air_docs())
    repo = _manual_repo(settings)
    original = repo.read_tree(repo.get_head_sha())
    target = zone(DW)
    assert read(client, DW)["items"]["total"] == 0

    def snapshot():
        with admin.connect() as db:
            return (
                _git_count(repo.repo_dir),
                *db.execute(
                    text("""
                  SELECT (SELECT count(*) FROM background_jobs
                          WHERE project_id='proj_air' AND kind='s07_build'),
                         (SELECT count(*) FROM distillation_proposals WHERE project_id='proj_air'),
                         (SELECT count(*) FROM distillation_revisions WHERE project_id='proj_air'),
                         (SELECT count(*) FROM distillation_decisions WHERE project_id='proj_air')
                    """)
                ).one(),
            )

    before = snapshot()
    edit = payload(client, DW, source=scenes(warehouse=True))

    def denied():
        assert client.post(target + "/drafts", json=edit, headers=member).status_code == 403
        assert client.get(target + "/scenario-editor", headers=member).status_code == 403

    denied()
    with admin.begin() as db:
        for table in ("iam_users", "project_members"):
            db.execute(
                text(f"UPDATE {table} SET role_id='maintainer' WHERE user_id=:uid"), {"uid": uid}
            )
    assert client.get(target + "/scenario-editor", headers=member).status_code == 200
    with admin.begin() as db:
        db.execute(
            text("DELETE FROM project_members WHERE project_id='proj_air' AND user_id=:uid"),
            {"uid": uid},
        )
    denied()
    assert client.get(DW, headers=member).status_code == 403
    assert snapshot() == before

    catalog = host + "/p/proj_air/knowledge/semantics?tab=scenarios"
    page.set_viewport_size(dict(width=1366, height=800))
    panel = page.get_by_label("场景目录")
    editor = page.get_by_test_id("scenario-editor")

    def button(name):
        return page.get_by_role("button", name=name, exact=True)

    testid = page.get_by_test_id

    def create(ref, title):
        initial = snapshot()
        page.goto(catalog)
        button("新建场景").press("Enter")
        editor.get_by_label("所属本体").select_option(PATH)
        editor.get_by_label("稳定键").fill(ref)
        editor.get_by_label("场景名称").fill(title)
        editor.get_by_label("场景说明").fill("业务说明")
        button("添加分组").press("Enter")
        editor.get_by_label("分组名称 1").fill("经营")
        for metric in (RATIO, SALES):
            for label in ("分组 1 指标", "概览"):
                editor.get_by_role("combobox", name=label).select_option(metric)
        button("上移概览第 2 项").press("Enter")
        button("YAML").press("Enter")
        field = editor.get_by_label("场景 YAML")
        original_yaml = field.input_value()
        for key, value in [
            ("overview_metrics", ["metric:air__net_ticket_cnt"]),
            ("document_refs", [{"doc_id": "outside"}]),
            ("concept_refs", ["concept:air__missing"]),
        ]:
            doc = yaml.safe_load(original_yaml)
            scene = doc["annotations"]["semantica"]["scenarios"][-1]
            assert scene["ref"] == ref and scene["overview_metrics"] == [SALES, RATIO]
            scene[key] = value
            invalid = yaml.safe_dump(doc, allow_unicode=True)
            field.fill(invalid)
            button("表单").press("Enter")
            expect(editor.get_by_role("alert")).to_contain_text(key)
            expect(field).to_have_value(invalid)
        assert snapshot() == initial
        field.fill(original_yaml.replace("业务说明", "核验说明"))
        button("表单").press("Enter")
        expect(editor.get_by_label("场景说明")).to_have_value("核验说明")
        first = send(editor, page)
        assert first.status == 201
        expect(editor).to_contain_text("修订 1 · 待人工审校")
        return first.json()["data"]["proposal_id"]

    def review(proposal):
        page.goto(host + "/p/proj_air/distillation/all")
        button("筛选").press("Enter")
        testid("select-distill-source-filter").select_option("manual")
        testid("distill-item-" + proposal).click()
        expect(testid("btn-distill-approve")).to_be_enabled()

    proposal = create(ADP, "机票 ADP")
    item = "/api/v1/distillation/proj_air/items/" + proposal
    stale = decision(read(client, item))
    review(proposal)
    testid("distill-review-comment").fill("请补充说明")
    testid("btn-distill-reject").press("Enter")
    testid("btn-distill-reopen").press("Enter")
    expect(testid("btn-distill-approve")).to_be_enabled()
    page.goto(catalog)
    panel.get_by_role("button", name="继续草稿").press("Enter")
    editor.get_by_label("场景说明").fill("已补充说明")
    revised = send(editor, page)
    assert revised.status == 201 and revised.json()["data"]["revision"] == 3
    expect(editor).to_contain_text("修订 3 · 待人工审校")
    marked = snapshot()
    assert client.post(item + "/decide", json=stale).status_code == 409
    assert snapshot() == marked
    review(proposal)
    testid("btn-distill-approve").press("Enter")
    testid("btn-commit-approved-revision").press("Enter")
    expect(testid("committed-git-sha")).to_be_visible()
    expect(page.get_by_label("交付进度")).to_contain_text("pending_dispatch")
    assert [d["action"] for d in read(client, item)["decisions"]] == ["reject", "reopen", "approve"]
    assert snapshot() == tuple(n + d for n, d in zip(before, (1, 1, 1, 3, 3), strict=True))

    second = create(MARKET, "机票大盘")
    review(second)
    testid("btn-distill-approve").press("Enter")
    expect(testid("btn-commit-approved-revision")).to_be_visible()
    expected = snapshot()
    args = dict(proposal_id=second, revision=1)
    _interrupt_commit(client, settings, args)
    head = repo.get_head_sha()
    assert snapshot()[:2] == (expected[0] + 1, expected[1])
    restored = data(client.post(target + "/commits/reconcile", json=args))
    assert restored["recovered_from_git"] and restored["commit_sha"] == head
    replay = data(client.post(target + "/commits", json=args))
    assert restored["build_job_id"] == replay["build_job_id"]
    assert snapshot()[:2] == (expected[0] + 1, expected[1] + 1)
    tree = repo.read_tree(head)
    assert set(tree) == set(original)
    assert all(tree[k] == original[k] for k in tree if k != PATH)
    assert yaml.safe_load(tree[PATH])["ontology"] == yaml.safe_load(original[PATH])["ontology"]
    index = read(client, DW, target_ref=SALES)
    assert index["commit_sha"] == head and index["items"]["total"] == 2
    for row in index["items"]["items"]:
        assert [m["ref"] for m in row["overview"]] == [SALES, RATIO]
    assert client.get(KB, params=dict(commit_sha=head)).status_code == 404
    hidden = client.get(zone(KB) + "/scenario-editor", params=dict(proposal_id=proposal))
    assert hidden.status_code in (403, 404, 409) and "已补充说明" not in hidden.text
    after = snapshot()
    page.goto(catalog)
    expect(panel).to_contain_text("已补充说明")
    expect(panel).to_contain_text("机票大盘")
    page.goto(host + "/p/proj_empty/knowledge/semantics?tab=scenarios")
    expect(panel).to_contain_text("当前版本暂无业务场景")
    with admin.connect() as db:
        assert db.execute(
            text(
                "SELECT storage_backend,status,release_id FROM projects "
                "LEFT JOIN knowledge_current USING(project_id) WHERE project_id='proj_empty'"
            )
        ).one() == ("postgresql", "active", None)
    assert snapshot() == after


def test_scenario_editor_round_trip(pg):
    auth, admin, _, member, uid = pg
    dist = Path(os.environ["STATIC"]).resolve(strict=True)
    meta = json.loads((dist / "build-meta.json").read_text())
    config = {key: meta[key] for key in ("app_version", "build_id", "git_sha")}
    settings = auth.app.state.settings.model_copy(
        update=dict(config, static_dir=dist, require_static_dir=True)
    )
    with TestClient(create_app(settings), headers=auth.headers) as client:
        with serve(client.app) as host, sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.set_default_timeout(10000)
                page.route(
                    "**/*",
                    lambda route: (
                        route.continue_()
                        if route.request.url.startswith(host + "/")
                        else route.abort()
                    ),
                )
                errors = []
                page.on("pageerror", lambda error: errors.append(type(error).__name__))
                assert page.request.get(host + "/build-meta.json").json() == meta
                check_knowledge(page, host, client, member)
                check_warehouse(page, host, client, admin, member, uid)
                assert not errors
                print("PASS Chromium", browser.version, "bundle", meta["bundle_hash"])
            finally:
                browser.close()
