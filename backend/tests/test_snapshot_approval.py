"""S11 and S06 must not promote stale Zone A evidence."""

import pytest
from native_adp_helpers import native_files
from test_document_snapshots import kb as kb
from test_document_snapshots import publish_version, stage

from semantica_agent.modules.distillation.usecases import _zone_a_anchors

QUEUE = "/api/v1/distillation/proj_kb"
DOCUMENTS = "/api/v1/knowledge/proj_kb/zone-a/documents"


def proposal(client, **evidence):
    response = client.post(
        f"{QUEUE}/proposals",
        json={
            "source": "manual",
            "title": "知识术语",
            "files": native_files()[:1],
            **evidence,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]


def anchor(task):
    return {"source_type": "zone_a", "doc_id": task["doc_id"], "version_id": task["version_id"]}


def approve(client, item):
    return client.post(
        f"{QUEUE}/items/{item['proposal_id']}/decide",
        json={
            "action": "approve",
            "expected_revision": item["current_revision"],
            "expected_manifest_sha256": item["manifest_sha256"],
            "expected_evidence_sha256": item["evidence_sha256"],
        },
    )


def assert_stale(client, item):
    response = approve(client, item)
    assert response.status_code == 409, response.text[:200]
    assert response.json()["code"] == "A_EVIDENCE_STALE"
    detail = client.get(f"{QUEUE}/items/{item['proposal_id']}").json()["data"]
    assert detail["status"] == "pending_review"
    assert detail["decisions"] == []
    assert detail["commit_status"] is None


def test_unpublished_document_cannot_support_approval(kb):
    client, _ = kb
    task = client.post(
        DOCUMENTS, files={"files": ("pending.md", b"# Pending\nDraft", "text/markdown")}
    ).json()["data"]["items"][0]
    assert_stale(client, proposal(client, evidence_items=[anchor(task)]))


def test_revision_must_replace_stale_evidence_before_approval(kb):
    client, settings = kb
    old = publish_version(client, settings)
    item = proposal(client, evidence_items=[anchor(old)])
    manual = proposal(client)
    new = publish_version(client, settings, "修订版")
    assert_stale(client, item)
    assert_stale(client, proposal(client, evidence_items=[anchor(old)]))

    draft = f"{QUEUE}/items/{item['proposal_id']}/draft"
    edited = client.patch(draft, json={"expected_revision": 1, "title": "仅修改标题"})
    assert edited.status_code == 409 and edited.json()["code"] == "A_EVIDENCE_STALE"
    assert_stale(client, item)
    replaced = client.patch(
        draft, json={"expected_revision": 1, "evidence_items": [anchor(new)]}
    ).json()["data"]
    assert replaced["a_snapshot_ref"] != item["a_snapshot_ref"]
    assert approve(client, replaced).status_code == 200
    assert approve(client, manual).status_code == 200


def test_withdrawal_invalidates_document_reference_before_approval_and_git_write(kb):
    client, settings = kb
    old = publish_version(client, settings)
    ref = f"{old['doc_id']}@{old['version_id']}#L2-L2"
    item = proposal(client, evidence_refs=[ref])
    approved = proposal(client, evidence_items=[anchor(old)])
    stage(client, "待核验")
    assert approve(client, approved).status_code == 200
    response = client.patch(f"{DOCUMENTS}/{old['doc_id']}/flags", json={"is_deprecated": True})
    assert response.status_code == 200
    assert_stale(client, item)
    commits = "/api/v1/knowledge/proj_kb/zone-c/commits"
    before = client.get(commits).json()["data"]
    commit = client.post(
        commits,
        json={"proposal_id": approved["proposal_id"], "revision": 1},
    )
    assert commit.status_code == 409
    assert commit.json()["code"] == "A_EVIDENCE_STALE"
    assert client.get(commits).json()["data"] == before

    # Restoring the same version cannot revive a decision based on withdrawn evidence.
    restored = client.patch(f"{DOCUMENTS}/{old['doc_id']}/flags", json={"is_deprecated": False})
    assert restored.status_code == 200
    assert_stale(client, item)
    assert approve(client, proposal(client, evidence_refs=[ref])).status_code == 200


def test_missing_snapshot_blocks_approval(kb):
    client, settings = kb
    old = publish_version(client, settings)
    item = proposal(client, evidence_items=[anchor(old)])
    root = settings.resolved_zone_a_snapshot_root
    root.rename(root.with_name("offline"))
    assert_stale(client, item)


@pytest.mark.parametrize(
    ("refs", "items", "conflicts", "expected"),
    [
        (["doc_air@v2#L1-L20"], [], [], {("doc_air", "v2")}),
        ([], [{"source_type": "zone_a"}], [], {("", "")}),
        ([], [], [{"side_b": {"doc_id": "doc_air", "version_id": "v2"}}], {("doc_air", "v2")}),
        (["example:air/margin#s1"], [{"source_type": "conversation"}], [], set()),
    ],
)
def test_document_anchors(refs, items, conflicts, expected):
    assert _zone_a_anchors(refs, items, conflicts) == expected


def test_unrelated_publication_does_not_invalidate_evidence(kb):
    # #39 3b53f16. Events on another document cannot invalidate either anchor encoding.
    from test_document_snapshots import confirm

    client, settings = kb
    old = publish_version(client, settings)
    ref = f"{old['doc_id']}@{old['version_id']}#L2-L2"
    for index, evidence in enumerate(
        (dict(evidence_items=[anchor(old)]), dict(evidence_refs=[ref]))
    ):
        item = proposal(client, **evidence)
        for i in range(2):
            other = stage(client, f"独立资料{i}", filename=f"other-{index}.md")
            confirm(client, settings, other)
        for withdrawn in (True, False):
            response = client.patch(
                f"{DOCUMENTS}/{other['doc_id']}/flags", json={"is_deprecated": withdrawn}
            )
            assert response.status_code == 200
        response = approve(client, item)
        assert response.status_code == 200, response.text
