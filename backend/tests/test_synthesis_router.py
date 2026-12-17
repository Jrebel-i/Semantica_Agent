"""S16 run inspection through authenticated project HTTP endpoints."""

import pytest
from test_document_snapshots import ZONE, confirm, stage
from test_document_snapshots import kb as kb
from test_frozen_sources import publish
from test_zone_c_git_commit import _seed_user_headers

from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.distillation.evidence_ledger import change, discover
from semantica_agent.modules.distillation.frozen_sources import freeze_sources

ROOT = "/api/v1/distillation/proj_kb/synthesis-runs/"


def test_authentication_and_project_grants_precede_run_lookup(kb):
    client, settings = kb
    outsider = _seed_user_headers(settings, user_id="outsider", username="peer", role_id="user")
    for suffix in ("", "/evidence"):
        url = ROOT + "missing" + suffix
        assert client.get(url, headers={"Authorization": ""}).status_code == 401
        assert client.get(url, headers=outsider).status_code == 403
        assert client.get(url, headers={"X-Semantica-Project": "proj_other"}).status_code == 400
        missing = client.get(url)
        assert missing.status_code == 404
        assert missing.json()["code"] == "SYNTHESIS_RUN_NOT_FOUND"


@pytest.fixture
def published(kb):
    client, settings = kb
    docs = [
        confirm(client, settings, stage(client, "禁止回显备注", filename=name))
        for name in ("orders.md", "details.md")
    ]
    params = publish(client)
    args = dict(
        engine=params["engine"],
        settings=settings,
        user_id=params["user_id"],
        frozen=freeze_sources(**params),
        task_id="task_81",
    )
    run = discover(**args, target="有效订单")
    return client, docs, args, run


def test_frozen_run_reports_unique_sources_and_empty_denominators(published):
    client, _, args, run = published
    response = client.get(ROOT + run.run_id)
    assert response.status_code == 200
    assert "禁止回显备注" not in response.text
    assert response.headers["Cache-Control"] == "no-store"
    data = response.json()["data"]
    assert data["synthesis_run_id"] == run.run_id
    assert data["project_id"] == "proj_kb"
    assert data["release_id"] == args["frozen"]["release_id"]
    assert data["phase"] == "discovered" and data["version"] == 1
    assert data["proposal_id"] is None and data["revision"] is None
    assert data["available_actions"] == ["resume", "reanalyze", "cancel"]
    counts = data["coverage"]
    assert counts["raw_mentions"] == counts["unique_sources"] == counts["denominator"] == 2
    assert counts["unique_rules"] == 0
    assert counts["blocked"] and counts["verification_rate"] == counts["merge_rate"] == 0
    empty = discover(**args, target="未提及")
    result = client.get(ROOT + empty.run_id).json()["data"]
    assert result["blocker"] == "无适用证据"
    assert result["coverage"]["denominator"] == 0
    assert result["coverage"]["verification_rate"] is result["coverage"]["merge_rate"] is None


def test_page_fences_revision_and_only_returns_anchor_and_rule_references(published):
    client, docs, args, run = published
    url = ROOT + run.run_id + "/evidence"
    pages = []
    for page in (1, 2):
        response = client.get(url, params=dict(page=page, page_size=1, status="PENDING"))
        assert response.status_code == 200
        assert "禁止回显备注" not in response.text
        assert response.headers["Cache-Control"] == "no-store"
        data = response.json()["data"]
        assert data["version"] == 1
        assert data["page"] == page and data["page_size"] == 1
        assert data["total"] == data["total_pages"] == 2
        (item,) = data["items"]
        assert "mentions" not in item and item["mention_count"] == 1
        assert item["required"] and item["reason"]
        anchor = item["anchor"]
        assert anchor["start_line"] == 2 and anchor["end_line"] == 3
        assert anchor["section_id"] and anchor["parser_version"]
        pages.append(item)
    assert {item["anchor"]["version_id"] for item in pages} == {doc["version_id"] for doc in docs}
    assert pages[0]["fingerprint"] < pages[1]["fingerprint"]
    rule = dict(
        target="有效订单",
        business_domain="机票",
        object="订单",
        applicable_scope="运营订单",
        effective_from=None,
        effective_to=None,
        statement_type="definition",
        assertion="不应回显规则正文",
        formula=None,
        unit="单",
        precision="整数",
        grain="订单",
        conditions=[],
        exceptions=[],
    )
    link = dict(rule=rule, status="EXTRACTED", reason="待交叉核对")
    with create_session_factory(args["engine"]).begin() as db:
        change(
            db, run, {pages[0]["fingerprint"]: [link]}, user_id=args["user_id"], expected_version=1
        )
    assert client.get(url, params=dict(expected_version=1)).status_code == 409
    response = client.get(url, params=dict(expected_version=2, status="EXTRACTED"))
    assert response.status_code == 200
    assert "不应回显规则正文" not in response.text
    data = response.json()["data"]
    assert data["total"] == 1 and data["version"] == 2
    (ref,) = data["items"][0]["rules"]
    assert ref["fingerprint"] and ref["conflict_quote"] is None and not ref["alternatives"]
    assert ref["status"] == "EXTRACTED" and ref["reason"] == "待交叉核对"
    counts = client.get(ROOT + run.run_id).json()["data"]["coverage"]
    assert counts["unique_rules"] == counts["by_status"]["PENDING"] == 1
    empty = client.get(url, params=dict(status="FAILED")).json()["data"]
    assert empty["items"] == [] and empty["total"] == empty["total_pages"] == 0
    for params in (
        dict(page=0),
        dict(page_size=101),
        dict(status="INVALID"),
        dict(expected_version=0),
    ):
        assert client.get(url, params=params).status_code == 422


def test_both_endpoints_recheck_current_membership_release_and_project_scope(published):
    client, docs, args, run = published
    reviewer = _seed_user_headers(
        args["settings"], user_id="reviewer", username="reviewer", role_id="maintainer"
    )
    other = client.post(
        "/api/v1/projects",
        json=dict(id="proj_other", name="另一项目", type="knowledge_only", initial_members=[]),
    )
    assert other.status_code == 201
    members_url = "/api/v1/projects/proj_kb/members"
    admin = dict(user_id=args["user_id"], role_id="admin")
    member = dict(user_id="reviewer", role_id="maintainer")

    def replace(members):
        version = client.get(members_url).json()["data"]["members_version"]
        response = client.put(members_url, json=dict(expected_version=version, members=members))
        assert response.status_code == 200, response.text

    urls = [ROOT + run.run_id, ROOT + run.run_id + "/evidence"]
    replace([admin, member])
    for url in urls:
        assert client.get(url, headers=reviewer).status_code == 200
        wrong = client.get(url.replace("proj_kb", "proj_other"))
        assert wrong.status_code == 404
        assert "有效订单" not in wrong.text
        assert client.get(url, params={"project_id": "proj_other"}).status_code == 400
    replace([admin])
    for url in urls:
        denied = client.get(url, headers=reviewer)
        assert denied.status_code == 403 and not denied.json()["data"]
        assert docs[0]["doc_id"] not in denied.text
    withdrawn = client.patch(
        ZONE + "/documents/" + docs[0]["doc_id"] + "/flags", json={"is_deprecated": True}
    )
    assert withdrawn.status_code == 200
    for url in urls:
        stale = client.get(url)
        assert stale.status_code == 409
        assert stale.json()["code"] == "A_EVIDENCE_STALE"
        assert not stale.json()["data"]
        assert "有效订单" not in stale.text and "unique_sources" not in stale.text
