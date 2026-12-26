"""Generated S04 discovery, version and S16 source budget regressions."""

import json
from itertools import product

from test_build_incremental import execute, submit
from test_build_sources import prepare_warehouse
from test_document_snapshots import ZONE, deliver, publish_version, stage
from test_document_snapshots import kb as kb
from test_frozen_sources import publish
from test_zone_b_publication import warehouse as warehouse

from semantica_agent.modules.distillation.frozen_sources import freeze_sources, load_sources


def test_folder_totals_respect_segment_boundaries_and_do_not_depend_on_pagination(kb):
    client, _ = kb
    client.post(ZONE + "/folders", json={"folder_path": "空/目录"}).raise_for_status()
    docs = {}
    for i, path in enumerate(("", "单", "订单", "订单/子", "订单/子", "订单/子表", "订单表")):
        name = f"test{i}.md"
        text = f"# 口径{i}\n" + ("A类" if i % 2 else "B类")
        response = client.post(
            ZONE + "/documents",
            data={"folder_path": path},
            files=[("files", (name, text.encode(), "text/markdown"))],
        )
        assert response.json()["data"]["accepted_count"] == 1
        docs[name] = (path, text)

    def visit(nodes):
        assert [n["path"] for n in nodes] == sorted(n["path"] for n in nodes)
        for node in nodes:
            yield node
            yield from visit(node["children"])

    def children(names, path):
        return {n for n in names if (docs[n][0] + "/").startswith(path + "/")}

    for q, folder in product(("", "  ", " a类 ", "订单", "不存在"), ("", "订单", "订单/子")):
        hits = {n for n, (p, t) in docs.items() if q.strip().lower() in (p + t).lower()}
        expected = children(hits, folder) if folder else hits
        seen = []
        for page in range(1, (len(expected) + 1) // 2 + 2):
            params = dict(search=q, folder_path=folder, page=page, page_size=2)
            result = client.get(ZONE + "/tree", params=params).json()["data"]
            assert result["total"] == len(expected)
            assert result["status_counts"]["all"] == len(docs)
            seen.extend(x["filename"] for x in result["items"])
            nodes = list(visit(result["folders"]))
            assert {n["path"] for n in nodes} == {p for p, _ in docs.values() if p} | {
                "空",
                "空/目录",
            }
            for node in nodes:
                assert node["doc_count"] == len(children(docs, node["path"]))
                assert node["matching_count"] == len(children(hits, node["path"]))
        assert set(seen) == expected and len(seen) == len(expected)


def test_page_and_version_reads_load_only_the_requested_documents(kb):
    from sqlalchemy import event

    from semantica_agent.modules.documents.models import ZoneADocument, ZoneADocumentVersion

    client, _ = kb
    paths = ["a%_B", "a%_b", "a%_B/单", "aX_B"]
    for i, folder in enumerate(paths):
        versions = []
        for n in range(4 if i == 0 else 1):
            text = f"# 口径\nİtem {n}"
            response = client.post(
                ZONE + "/documents",
                data={"folder_path": folder},
                files=[("files", (f"{i}.md", text.encode(), "text/markdown"))],
            )
            item = response.json()["data"]["items"][0]
            assert item["outcome"] == "accepted"
            versions.append(item["version_id"])
        if i == 0:
            detail = ZONE + "/documents/" + item["doc_id"]
            history = versions

    loaded = []

    def track(row, context):
        loaded.append(row)

    event.listen(ZoneADocument, "load", track)
    event.listen(ZoneADocumentVersion, "load", track)
    try:
        for page, query in product((1, 2, 3, 10**30), ("", "i\u0307tem", "İtem 3", "口径\na%_b")):
            loaded.clear()
            params = dict(folder_path=paths[0], page=page, page_size=1, search=query)
            result = client.get(ZONE + "/tree", params=params).json()["data"]
            assert result["total"] == (1 if query.endswith("3") else 2)
            assert len(loaded) <= len(result["items"])
            assert all(row["folder_path"] in (paths[0], paths[2]) for row in result["items"])
        for version in [None, *history]:
            loaded.clear()
            params = {"version_id": version} if version else {}
            data = client.get(detail, params=params).json()["data"]
            assert [v["version_id"] for v in data["versions"]] == history[::-1]
            assert data["active_version"]["version_id"] == (version or history[-1])
            assert len([v for v in loaded if isinstance(v, ZoneADocumentVersion)]) <= 1
    finally:
        event.remove(ZoneADocument, "load", track)
        event.remove(ZoneADocumentVersion, "load", track)


def test_all_document_views_pin_the_release_across_reimports_and_repeated_flag_updates(kb):
    # #117 c4df3bc. A requested historical version must never move the active release.
    client, settings = kb
    versions = []
    for index in range(3):
        latest = publish_version(client, settings, f"第{index}版")
        versions.append(latest["version_id"])
        doc = ZONE + "/documents/" + latest["doc_id"]
        for publish_now in (False, True):
            if publish_now:
                execute(client, submit(client, "incremental" if index else "full"))
            expected = versions[-1] if publish_now else versions[-2] if index else None
            (item,) = client.get(ZONE + "/tree").json()["data"]["items"]
            views = [item]
            for version in versions:
                views.append(client.get(doc, params={"version_id": version}).json()["data"])
            for frozen in (True, True, False):
                views.append(
                    client.patch(doc + "/flags", json={"is_frozen": frozen}).json()["data"]
                )
            assert {view["effective_version_id"] for view in views} == {expected}
            assert {view["published_version_id"] for view in views} == {versions[-1]}


def test_snapshot_pointer_advances_once_per_latest_delivered_version(kb):
    # #39 3b53f16. Replay, missing delivery and the previous digest during reimport.
    client, settings = kb
    old = None
    invalid = "0" * 64
    for i in range(3):
        task = stage(client, f"业务定义{i}")
        url = f"{ZONE}/migration-tasks/{task['task_id']}/confirm"
        document = f"{ZONE}/documents/{task['doc_id']}"
        digest = task["candidate_manifest_sha256"]
        for delivered in (False, True):
            if delivered:
                assert deliver(client, settings, task) == digest
            for supplied in (invalid, digest, digest):
                accepted = delivered and supplied == digest
                response = client.post(url, json=dict(manifest_sha256=supplied))
                assert response.status_code == (200 if accepted else 409)
                if accepted:
                    old = task["version_id"]
                assert client.get(document).json()["data"]["published_version_id"] == old
        invalid = digest
        events = client.get(ZONE + "/snapshots").json()["data"]["events"]
        assert [event["kind"] for event in events] == ["added"] + ["revised"] * i


def test_search_and_status_intersect_without_changing_global_totals(kb):
    client, settings = kb
    published = publish_version(client, settings, "命中正文")
    active = stage(client, "命中正文", filename="new.md")
    missing = stage(client, "无此词", filename="other.md")
    status = {row["doc_id"]: row["status"] for row in (published, active, missing)}
    for state, search in product(("synced", "pending", "migrating", "failed"), ("", "命中正文")):
        result = client.get(ZONE + "/tree", params=dict(status=state, search=search)).json()["data"]
        expected = {
            doc
            for doc, s in status.items()
            if state == s and (not search or doc != missing["doc_id"])
        }
        assert {row["doc_id"] for row in result["items"]} == expected
        assert result["status_counts"]["all"] == 3
        assert result["status_counts"]["synced"] == 1


def test_full_c_zone_evidence_fits_once_or_is_not_returned(warehouse):
    # #110 597070e. The complete structured asset and anchor fit in a single page.
    prepare_warehouse(warehouse)
    params = publish(warehouse[0], "proj_dw")
    frozen = freeze_sources(**params)
    options = {key: params[key] for key in ("engine", "settings", "user_id")}
    options.update(frozen=frozen, query="metric:air__net_sales_amt", zone="C")
    whole = load_sources(**options)
    (item,) = whole["items"]
    text = json.dumps(item["payload"], ensure_ascii=False, sort_keys=True)
    assert "text" not in item and item["anchor"]["excerpt"] == text[:400]
    size = len(json.dumps(whole, ensure_ascii=False).encode())
    for budget in (1, size // 2, size - 1, size, size + 64, size * 2):
        page = load_sources(**options, max_bytes=budget)
        if budget >= size + 64:
            assert page == whole
        if page["items"]:
            assert page == whole and size <= budget
        else:
            assert page["next_offset"] is not None
            assert load_sources(**options, offset=page["next_offset"]) == whole
