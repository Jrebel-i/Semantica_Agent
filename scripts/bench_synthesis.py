"""From backend/ run PYTHONPATH=src:tests python -m pytest -qs ../scripts/bench_synthesis.py.

HTTP replays use isolated SQLite files. In-memory cases share twelve targets
per document and exercise dense quarantine spans within one document.
"""

import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from bench_common import measure
from native_adp_helpers import REVIEW, data
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from test_native_scenarios_pending import pending
from test_zone_b_publication import warehouse as warehouse

from semantica_agent.modules.distillation import synthesis_records as records
from semantica_agent.modules.distillation import synthesis_tasks as tasks
from semantica_agent.modules.distillation.evidence_ledger import Evidence, Run
from semantica_agent.modules.distillation.synthesis_preview import (
    SynthesisPreview,
    _evidence,
    advance_review,
    publication_closed,
)
from semantica_agent.modules.documents.models import ZoneADocument, ZoneADocumentVersion
from semantica_agent.modules.iam.models import IamRole, IamUser
from semantica_agent.modules.projects.models import Project, ProjectMember
from semantica_agent.modules.semantics.batch_validator import manifest_digest, manifest_version

pytest_plugins = ("conftest",)


def _engine(*models):
    engine = create_engine("sqlite://")
    for table in models:
        table.__table__.create(engine)
    return engine


@pytest.mark.parametrize(
    ("protocol", "names"),
    [
        ("legacy", ("primary", "verifier")),
        ("semantic_v2", ("primary", "verifier_1", "verifier_2")),
    ],
)
def test_frozen_configuration(protocol, names):
    window = SimpleNamespace(version="v", output_reserve=8000, audit_output_reserve=4000)
    models = [
        SimpleNamespace(model=m, version=1, disable_thinking=False, window=window) for m in names
    ]
    policy = SimpleNamespace(protocol_version=protocol, policy_digest="frozen", escalation=None)
    if protocol == "semantic_v2":
        assert len(names) == len(set(names)) == 3
    clear = getattr(getattr(records, "_protocol_digests", None), "cache_clear", None)
    for phase in ("cold", "warm"):
        measure(
            f"synthesis/config/{protocol}/{phase}",
            lambda: records.configuration(models, policy=policy),
            prepare=clear if phase == "cold" else None,
            result=records.digest,
        )


@pytest.mark.parametrize("n", [3, 1000, 5000])
def test_migration(n):
    engine = _engine(IamRole, IamUser, Project, ProjectMember, tasks.Task)
    now = datetime.now(UTC)
    common = dict(created_at=now, updated_at=now)
    perms = '["ask:chat","knowledge:assets","distill:manage"]'
    body = tasks.StartMigration(mode="full", preview_digest="a" * 64, idempotency_key="one")
    terms = [f"订单{i:02}" for i in range(12)]
    docs = {f"doc_{i}": dict(terms=terms, version=f"v{i}", sha=f"{i:064x}") for i in range(n)}
    tasks._apply_target_triage(docs, [])
    with Session(engine) as db, db.begin():
        db.add(IamRole(role_id="r", name="role", description="", permissions_json=perms, **common))
        db.add(
            IamUser(
                user_id="u",
                role_id="r",
                username="u",
                display_name="u",
                auth_method="local",
                status="active",
                **common,
            )
        )
        db.add(
            Project(
                project_id="p",
                name="p",
                project_type="knowledge_only",
                status="active",
                provision_state_json="{}",
                owner_token="example",
                **common,
            )
        )
        db.add(ProjectMember(project_id="p", user_id="u", role_id="r", **common))
        db.add(
            tasks.Task(
                task_id="t",
                project_id="p",
                user_id="u",
                mode="full",
                key=body.idempotency_key,
                request_digest=tasks.digest(body.model_dump()),
                dependencies=docs,
                frozen={"project_id": "p"},
            )
        )
    for target in (None, terms[0]):
        mode = "selected" if target else "full"
        scope = tasks.MigrationScope(mode=mode, target=target)
        assert measure(
            f"synthesis/targets/{mode}/{n}",
            lambda s=scope: tasks.select_targets(None, "p", s, docs, {}),
            batch=64 if n == 3 else 1,
        ) == (n, [target] if target else terms)
    assert (
        measure(
            f"synthesis/replay/{n}",
            lambda: tasks.start(engine, None, "p", "u", body).task_id,
            batch=8 if n == 3 else 1,
        )
        == "t"
    )


@pytest.mark.parametrize("n", [2, 1000, 5000])
def test_publication(n):
    engine = _engine(Evidence)
    run = SimpleNamespace(run_id="r")
    rows = []
    for i in range(n * 2):
        span = dict(
            project_id="p", doc_id="doc_a", version_id="v", start_line=i + 1, end_line=i + 1
        )
        rows.append(
            dict(
                run_id="r",
                fingerprint=f"{i:064x}",
                anchor=span,
                mentions=[{"mention_id": str(i)}],
                rules=[],
                required=True,
                status="MERGED" if i % 2 else "QUARANTINED",
                reason="",
            )
        )
    with Session(engine) as db:
        db.execute(Evidence.__table__.insert(), rows)
        db.commit()
        assert measure(
            f"synthesis/publication/{n}",
            lambda: publication_closed(db, [run]),
            batch=20 if n == 2 else 1,
        )
        assert not publication_closed(db, [run], [rows[0]["anchor"]])


@pytest.mark.parametrize("n", [4, 2000])
def test_review_evidence(n):
    engine = _engine(Evidence, ZoneADocument, ZoneADocumentVersion)
    run = SimpleNamespace(project_id="p", run_id="r", source="migration", target="订单")
    rows, old = [], []
    for i in range(1, n + 1):
        span = dict(doc_id="doc_a", version_id="v", start_line=3 * i, end_line=3 * i + 1)
        rows.append(
            dict(
                run_id="r",
                fingerprint=f"{i:064x}",
                anchor=span,
                mentions=[],
                rules=[],
                required=False,
                status="EXCLUDED",
                reason="排除",
            )
        )
        line = 3 * i + (2 if i % 2 else 0)
        old.append(dict(span, start_line=line, end_line=line, evidence_id=str(i)))
    revision = SimpleNamespace(
        evidence_refs_json="[]",
        evidence_items_json=json.dumps(old),
        files_json="[]",
        base_commits_json="{}",
        manifest_version=manifest_version([]),
        manifest_sha256=manifest_digest([]),
    )
    with Session(engine) as db:
        db.execute(Evidence.__table__.insert(), rows)
        db.commit()
        assert measure(
            f"synthesis/review/evidence/{n}",
            lambda: _evidence(db, run, revision),
            result=lambda data: (data[0], [item.evidence_id for item in data[1]]),
            batch=20 if n == 4 else 1,
        ) == ([], [str(i) for i in range(1, n + 1, 2)])


@pytest.mark.parametrize("n", [4, 8192])
def test_progress(n):
    engine = _engine(records.BatchRecord)
    with Session(engine) as db:
        db.execute(
            records.BatchRecord.__table__.insert(),
            [
                dict(
                    run_id="r",
                    ordinal=i,
                    digest=f"{i:064x}",
                    stage="extract",
                    state="verified",
                    inputs=[],
                    attempts=[
                        dict(job="job" if i < n - 1 else "tail", request=f"{i:032x}", version=1)
                    ],
                )
                for i in range(n)
            ],
        )
        db.commit()
        for job in ("job", "tail", "missing"):
            assert measure(
                f"synthesis/progress/{job}/{n}",
                lambda j=job: records.has_durable_job_progress(db, "r", j),
                batch=64 if n == 4 else 1,
            ) == (job != "missing")


@pytest.mark.parametrize("n", [3, 1000])
def test_review(n):
    engine = _engine(Run, SynthesisPreview)
    proposal = SimpleNamespace(
        project_id="p", proposal_id="review", source="migration", current_revision=1
    )
    with Session(engine) as db:
        db.add(
            SynthesisPreview(
                preview_id="draft",
                run_id="0",
                run_version=1,
                project_id="p",
                proposal_id="review",
                revision=1,
                digest="a" * 64,
                draft={
                    "evidence_items": [
                        dict(evidence_id=str(i), doc_id=f"doc_{i}", start_line=1, end_line=4)
                        for i in range(n)
                    ]
                },
            )
        )
        db.execute(
            Run.__table__.insert(),
            [
                dict(
                    run_id=str(i),
                    task_id="t",
                    project_id="p",
                    user_id="u",
                    source="migration",
                    target=f"订单{i}",
                    frozen={
                        "project_id": "p",
                        "project_type": "warehouse",
                        "manifest_digest": "a" * 64,
                    },
                    config={"rules": "semantic-v15", "policy_digest": "b" * 64},
                    phase="merged",
                    proposal_id="review",
                    revision=1,
                )
                for i in range(n)
            ],
        )
        db.commit()

        def check(refresh):
            assert refresh.run_id == "0"
            result = sorted((r.run_id, r.version, r.revision) for r in db.dirty)
            db.rollback()
            return result

        assert measure(
            f"synthesis/review/{n}", lambda: advance_review(db, proposal, 1), result=check
        ) == sorted((str(i), 2, 2) for i in range(n))


@pytest.mark.parametrize("n", [2, 100, 1000])
def test_unassigned_replay(warehouse, n):
    client, url = warehouse[0], REVIEW + "/proposals"
    metric = pending(f"metric:air__profit_{n}", "利润", "结算收入减去成本", [])
    items = [dict(excerpt=f"复核第 {i} 个账期。", source_type="manual") for i in range(n)]
    body = dict(title="利润", source="manual", unassigned_metric=metric, evidence_items=items)
    first = data(client.post(url, json=body))
    body["evidence_items"] = items[::-1]

    def check(detail):
        assert detail == first  # Compare IDs and timestamps within each database.
        return (
            detail["status"],
            detail["current_revision"],
            detail["files"],
            detail["impact_summary"]["unassigned_metric"],
            [(i["source_type"], i["target_ref"], i["excerpt"]) for i in detail["evidence_items"]],
        )

    assert measure(
        f"synthesis/unassigned/replay/{n}", lambda: data(client.post(url, json=body)), result=check
    ) == ("pending_review", 1, [], metric, [("manual", metric["ref"], i["excerpt"]) for i in items])
