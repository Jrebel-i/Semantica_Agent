"""From backend/ run PYTHONPATH=src:tests python -m pytest -qs ../scripts/bench_proposals.py.

Set SEMANTICA_TEST_PG_BIN for disposable PostgreSQL with pgvector. Time authenticated
S11 HTTP reads including JSON decoding. Synthetic histories use three native Air files
per revision. All records have fixed identifiers and timestamps for response comparison.
"""

import json
from datetime import UTC, datetime, timedelta
from hashlib import sha256

import test_postgres_projects as sandbox
import yaml
from bench_common import measure
from native_air import air_docs
from semantica_agent.modules.distillation.models import (
    DistillationDecision,
    DistillationProposal,
    DistillationRevision,
)
from sqlalchemy import insert
from sqlalchemy.orm import Session
from test_project_pg import BASE, PAYLOAD

pytestmark = sandbox.pytestmark
pg = sandbox.pg
NOW = datetime(2026, 1, 1, tzinfo=UTC)
HISTORY = {"p000": 1, "p001": 10, "p002": 50, "p003": 150}


def _seed(owner, pid):
    layers = {"ontology": "ontology", "mappings": "mapping", "semantic_models": "semantic"}
    docs = air_docs()
    files = [
        dict(
            file_path=path,
            operation="create",
            layer=layers[path.partition("/")[0]],
            template_version=1,
            base_commit=None,
            yaml_content=raw,
            structured_doc=yaml.safe_load(raw),
            content_sha256=sha256(raw.encode()).hexdigest(),
            diff_text="\n".join("+" + line for line in raw.splitlines()),
        )
        for path, raw in docs.items()
    ]
    body = json.dumps(files, ensure_ascii=False)
    bases = json.dumps(dict.fromkeys(docs))
    pairs = json.dumps([dict(old_field=f"col_{i}", new_field=f"target_{i}") for i in range(12)])
    proposals, revisions, decisions = [], [], []
    for index in range(100):
        key = f"p{index:03}"
        size = HISTORY.get(key, 1)
        identity = dict(proposal_id=key, project_id=pid)
        proposals.append(
            dict(
                identity,
                source="manual",
                title=f"机票销售口径 {index}",
                current_revision=size,
                evidence_fingerprint=key,
                field_pairs_json=pairs,
                created_by_user_id="owner",
                created_by_username="owner",
                created_at=NOW,
                updated_at=NOW + timedelta(hours=1),
            )
        )
        for number in range(1, size + 1):
            record = dict(
                identity,
                revision=number,
                manifest_sha256=f"{number:064x}",
                evidence_sha256=f"{number + 1:064x}",
                base_commits_json=bases,
                created_at=NOW + timedelta(seconds=number),
            )
            revisions.append(
                dict(
                    record,
                    revision_id=f"{key}-{number}",
                    files_json=body,
                    evidence_items_json=json.dumps([dict(evidence_id=f"e{number}")]),
                    field_pairs_json=pairs,
                    impact_summary_json=json.dumps({"affected_metrics": ["metric:air__sales"]}),
                    summary_note=f"第 {number} 次编辑",
                    edited_by_user_id="editor",
                    edited_by_username="editor",
                )
            )
            if number < size:
                decisions.append(
                    dict(
                        record,
                        decision_id=f"{key}-{number}",
                        action="reject",
                        reviewer_user_id="reviewer",
                        reviewer_username="reviewer",
                        comment="请核对票款范围",
                    )
                )
    with Session(owner) as db, db.begin():
        db.execute(insert(DistillationProposal), proposals)
        db.execute(insert(DistillationRevision), revisions)
        db.execute(insert(DistillationDecision), decisions)


def test_review(pg):
    client, owner, *_ = pg
    assert client.post(BASE, json=dict(PAYLOAD, type="warehouse")).status_code == 201
    pid = PAYLOAD["id"]
    _seed(owner, pid)
    root = f"/api/v1/distillation/{pid}/items"

    def sample(name, path):
        def read():
            response = client.get(root + path)
            assert response.status_code == 200, response.text[:300]
            return response.json()["data"]

        return measure(f"review_{name}", read)

    for size in (20, 100):
        page = sample(f"list{size}", f"?page_size={size}")
        assert page["total"] == 100 and len(page["items"]) == size
    for key, size in HISTORY.items():
        detail = sample(f"detail{size}", f"/{key}")
        assert len(detail["revisions"]) == detail["current_revision"] == size
        assert len(detail["decisions"]) == size - 1 and len(detail["files"]) == 3
    assert sample("revision", "/p003/revisions/2")["revision"] == 2
