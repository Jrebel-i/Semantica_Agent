"""Wave 0 migration, governance and feedback contracts."""

import hashlib
import io
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from threading import Barrier

import pytest
from alembic import command
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from test_chat_runs import BODY, events, setup
from test_chat_sessions import chat as chat
from test_chat_sessions import data
from test_document_snapshots import kb as kb
from test_investigation import CLAIM, TERM, section
from test_investigation import worker as worker

from semantica_agent.config import Settings
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import get_sqlite_file_path
from semantica_agent.db.migrate import build_alembic_config, get_expected_migration_head
from semantica_agent.modules.distillation.evolution_models import (
    ProjectDailyBudget,
    ProjectEvolutionPolicy,
    ZoneBGrainDeclaration,
)
from semantica_agent.modules.distillation.feedback import Feedback, Mention, checked
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.projects.pg_scope import authorize_evolution_scope

OLD = "0064_user_directory"
HEAD = "0066_grain_declaration_rls"
TABLES = ("zone_b_grain_declarations", "project_evolution_policies", "project_daily_budgets")


def test_evolution_head_and_replay(kb):
    assert get_expected_migration_head() == "0071_zone_bc_reconcile_schema"
    # Replay only the original 0065/0066 pair for the schema equality checks below.
    url = kb[1].database_url
    cfg = build_alembic_config(url)
    command.downgrade(cfg, OLD)
    with sqlite3.connect(get_sqlite_file_path(url)) as db:
        db.execute("PRAGMA foreign_keys=ON")

        def schema():
            return db.execute("SELECT type,name,sql FROM sqlite_master ORDER BY name").fetchall()

        before = schema()
        command.upgrade(cfg, HEAD)
        after = schema()
        command.downgrade(cfg, "0065_evolution_foundation")
        assert schema() == after
        command.upgrade(cfg, HEAD)
        assert schema() == after
        command.stamp(cfg, OLD)
        command.upgrade(cfg, HEAD)
        assert schema() == after
        for table in TABLES:
            assert ("table", table) in [row[:2] for row in after]
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        command.downgrade(cfg, OLD)
        assert schema() == before
        command.upgrade(cfg, HEAD)
        db.execute(
            "INSERT INTO project_evolution_policies(project_id,updated_at) "
            "VALUES ('proj_kb',CURRENT_TIMESTAMP)"
        )
        db.commit()
        with pytest.raises(RuntimeError, match="project_evolution_policies"):
            command.downgrade(cfg, OLD)
        assert schema() == after
        assert db.execute("SELECT project_id FROM project_evolution_policies").fetchone() == (
            "proj_kb",
        )
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


def test_evolution_postgres_sql():
    cfg = build_alembic_config("postgresql+psycopg:///db")
    cfg.output_buffer = io.StringIO()
    command.upgrade(cfg, f"{OLD}:{HEAD}", sql=True)
    up = cfg.output_buffer.getvalue()
    assert "CREATE SCHEMA IF NOT EXISTS semantica_evolution" in up
    for table in TABLES:
        name = f"semantica_evolution.{table}"
        assert f"CREATE TABLE IF NOT EXISTS {name}" in up
        assert f"ALTER TABLE {name} FORCE ROW LEVEL SECURITY" in up
        assert f"DROP POLICY IF EXISTS evolution_project_scope ON {name}" in up
    assert (
        "WITH CHECK (project_id = NULLIF(current_setting('semantica.project_id', true), '') "
        "AND current_setting('semantica.evolution_scope', true) = 'authorized' "
        "AND current_user = 'semantica_runtime')" in up
    )
    assert (
        "uq_live_grain_declaration ON semantica_evolution.zone_b_grain_declarations "
        "(project_id, batch_id, table_fqn, scope_hash, schema_core_hash) WHERE state = 'CONFIRMED'"
        in up
    )
    assert (
        "GRANT SELECT (project_id, declaration_id, batch_id, table_fqn, scope_hash, "
        "schema_core_hash, grain_digest, state, version) ON "
        "semantica_evolution.zone_b_grain_declarations TO semantica_builder" in " ".join(up.split())
    )
    assert (
        "uq_distillation_project_revision ON distillation_revisions (project_id, revision_id)" in up
    )
    assert (
        "uq_zone_b_project_snapshot ON zone_b_table_snapshots (project_id, snapshot_table_id)" in up
    )
    assert "GRANT SELECT, INSERT, UPDATE ON semantica_evolution.zone_b_grain_declarations" in up
    assert "TO semantica_runtime" in up and "pg_roles" in up
    cfg.output_buffer = io.StringIO()
    command.downgrade(cfg, f"{HEAD}:{OLD}", sql=True)
    down = cfg.output_buffer.getvalue()
    assert up.count("ADD COLUMN IF NOT EXISTS") == down.count("DROP COLUMN IF EXISTS") == 9
    assert down.count("DROP TABLE IF EXISTS semantica_evolution.") == 3
    assert "RAISE EXCEPTION" in down and "DROP SCHEMA IF EXISTS semantica_evolution" in down


def _revision(db, owner, worker, release):
    from semantica_agent.modules.distillation.feedback import record
    from semantica_agent.modules.distillation.models import DistillationRevision
    from semantica_agent.modules.distillation.usecases import _register_draft, _revision_digest
    from semantica_agent.modules.iam.usecases import resolve_job_actor
    from semantica_agent.modules.semantics.mapping_types import build_assets
    from semantica_agent.modules.semantics.models import ZoneCFile

    now = datetime.now(UTC)
    path = "ontology/order.ontology.yaml"
    ref = "concept:air__valid"
    old = dict(
        concept="Valid",
        type="ValueType",
        extends=["String"],
        description=CLAIM + " ",
        annotations=dict(semantica=dict(schema_version=1, ref=ref, display_name=TERM)),
    )
    doc = dict(version="0.3.0.dev0", name="order", description="订单", ontology=[old])
    original = json.dumps(doc, ensure_ascii=False)
    db.add(
        ZoneCFile(
            file_id="file",
            project_id="proj_kb",
            file_path=path,
            layer="ontology",
            template_version=1,
            yaml_content=original,
            content_sha256=hashlib.sha256(original.encode()).hexdigest(),
            commit_sha="base",
            updated_by=owner,
            created_at=now,
            updated_at=now,
        )
    )
    db.commit()
    project = db.get(Project, "proj_kb")
    feedback = record(
        db,
        project=project,
        uid=owner,
        channel="gaps",
        ref="session",
        release=release,
        backend="postgresql",
        question="如何计算有效订单？",
        missing=[TERM],
        searched=["业务文档"],
    )
    item = section()
    item["mentions"][0].pop("applicable_scope", None)
    worker.items = [
        item,
        dict(
            zone="C",
            ref=ref,
            text=json.dumps(old),
            payload=build_assets({path: doc})[ref].payload,
            name=TERM,
            path=path,
            anchor=dict(source_type="zone_c", target_ref=ref, version_id="base"),
        ),
    ]
    result = worker.run(source_id=feedback.item_id, user_id=owner)
    assert result.status == "RESOLVED"
    actor = resolve_job_actor(
        db, user_id=owner, job_id=feedback.job_id, project_id=project.project_id
    )
    proposal = _register_draft(db, project, actor, result.proposal, feedback.job_id, now)
    feedback.details = dict(
        feedback.details,
        proposal_id=proposal.proposal_id,
        attempts=[
            dict(
                job=feedback.job_id,
                status=result.status,
                evidence=[a.model_dump() for a in result.evidence],
            )
        ],
    )
    feedback.status = result.status
    db.flush()
    rev = db.scalars(
        select(DistillationRevision).where(DistillationRevision.proposal_id == proposal.proposal_id)
    ).one()
    assert [p["status"] for p in json.loads(rev.pending_items_json)] == ["RESOLVED"]
    impact = json.loads(rev.impact_summary_json)
    (change,) = impact["changed_keys"]

    def freeze(**changes):
        summary = impact | changes
        return dict(
            impact_summary_json=json.dumps(summary), evidence_sha256=_revision_digest(rev, summary)
        )

    return rev, change, freeze, feedback


def test_policy_defaults_blockers_and_read_failure(kb, worker):
    from test_document_snapshots import publish_version
    from test_frozen_sources import publish

    publish_version(*kb, text="")
    release = publish(kb[0])["release_id"]
    from semantica_agent.modules.distillation.evolution_policy import (
        resolve_effective_approval_mode,
    )

    settings = Settings(distillation_require_manual_approval=False)
    with Session(kb[0].app.state.engine) as db:
        owner = db.get(Project, "proj_kb").created_by
        rev, change, freeze, feedback = _revision(db, owner, worker, release)

        def resolve(**changes):
            options = dict(
                actor_user_id=owner,
                revision_id=rev.revision_id,
                risk_level="L0",
                proposal_source="gaps",
                has_topic_disclosure=False,
                is_user_correction_claim=False,
                is_evidence_only=False,
            )
            return resolve_effective_approval_mode(db, settings, "proj_kb", **(options | changes))

        manual = (False, "manual_all")
        assert resolve() == manual
        assert resolve(proposal_source="evolution") == (False, "manual_all")
        policy = ProjectEvolutionPolicy(project_id="proj_kb")
        db.add(policy)
        db.flush()
        assert resolve() == manual
        policy.approval_mode = "tiered_auto"
        db.flush()
        assert resolve() == manual
        policy.tier0_auto_enabled = True
        db.flush()
        assert resolve() == (True, "tiered_auto")
        from semantica_agent.modules.distillation.models import DistillationProposal

        proposal = db.get(DistillationProposal, rev.proposal_id)
        proposal.evidence_refs_json = "[]"
        assert resolve() == manual
        proposal.evidence_refs_json = rev.evidence_refs_json
        for key, value in [
            ("project_id", "other"),
            ("channel", "correction"),
            ("details", dict(feedback.details, proposal_id="other")),
            ("details", dict(feedback.details, expected_definition="用户建议")),
            ("details", dict(feedback.details, evidence_refs=["COR-old"])),
            ("details", dict(feedback.details, user_correction_claim=True)),
        ]:
            before = getattr(feedback, key)
            setattr(feedback, key, value)
            assert resolve() == manual
            setattr(feedback, key, before)
        for key, value in [
            ("evidence_refs_json", []),
            ("evidence_refs_json", ["COR-old"]),
            ("evidence_refs_json", ["GAP-missing"]),
            ("evidence_items_json", []),
            (
                "evidence_items_json",
                [dict(source_type="conversation", target_ref="COR-user", excerpt="用户建议")],
            ),
            (
                "pending_items_json",
                [dict(json.loads(rev.pending_items_json)[0], status="UNRESOLVED")],
            ),
        ]:
            before = getattr(rev, key)
            setattr(rev, key, json.dumps(value))
            if key == "evidence_refs_json":
                proposal.evidence_refs_json = rev.evidence_refs_json
            rev.evidence_sha256 = freeze()["evidence_sha256"]
            assert resolve() == manual
            setattr(rev, key, before)
            proposal.evidence_refs_json = rev.evidence_refs_json
            rev.evidence_sha256 = freeze()["evidence_sha256"]
        for parents, allowed in [({}, True), ({"ontology/order.ontology.yaml": "unknown"}, False)]:
            frozen = freeze(evidence_parents=parents)
            rev.impact_summary_json = frozen["impact_summary_json"]
            rev.evidence_sha256 = frozen["evidence_sha256"]
            assert resolve()[0] is allowed
        rev.impact_summary_json = freeze()["impact_summary_json"]
        rev.evidence_sha256 = freeze()["evidence_sha256"]
        assert resolve()[0]
        assert resolve(risk_level=None) == (True, "tiered_auto")
        for level in ("L0", "L1", "L2", "L3"):
            frozen = freeze(risk_level=level)
            rev.impact_summary_json = frozen["impact_summary_json"]
            rev.evidence_sha256 = frozen["evidence_sha256"]
            assert resolve(risk_level=None)[0] is (level == "L0")
        rev.impact_summary_json = freeze()["impact_summary_json"]
        rev.evidence_sha256 = freeze()["evidence_sha256"]
        for level in ("L1", "L2", "L3", "unexpected"):
            assert resolve(risk_level=level) == manual
        for source in (
            "correction",
            "manual",
            "unrecognized",
            "b_zone_alignment",
            "conversation",
            "coldstart",
        ):
            assert resolve(proposal_source=source) == manual
        for flag in ("has_topic_disclosure", "is_user_correction_claim", "is_evidence_only"):
            assert resolve(**{flag: True}) == manual
        assert resolve(actor_user_id=None) == resolve(revision_id=None) == manual
        for changes in [
            dict(changed_keys=[dict(change, kind=kind)])
            for kind in ("metric", "formula", "binding", "pending_metric", "topic", "unknown")
        ] + [
            dict(promotions={"metric:x": {}}),
            dict(affected_metrics=["metric:x"]),
            dict(topic_disclosure=True),
            dict(evidence_only=True),
            dict(user_correction_claim=True),
            dict(changed_keys=[]),
        ]:
            frozen = freeze(**changes)
            rev.impact_summary_json = frozen["impact_summary_json"]
            rev.evidence_sha256 = frozen["evidence_sha256"]
            assert resolve() == manual
        rev.impact_summary_json = freeze()["impact_summary_json"]
        assert resolve() == manual
        rev.evidence_sha256 = freeze()["evidence_sha256"]
        assert resolve()[0]
        # B1-R3-1: real investigation evidence for concept A cannot auto-approve concept B.
        other_path = "ontology/other.ontology.yaml"
        other_ref = "concept:air__other"
        other_old = dict(
            concept="Other",
            type="ValueType",
            extends=["String"],
            description="其他概念定义 ",
            annotations=dict(semantica=dict(schema_version=1, ref=other_ref, display_name="其他")),
        )
        other_doc = dict(
            version="0.3.0.dev0", name="other", description="其他", ontology=[other_old]
        )
        other_orig = json.dumps(other_doc, ensure_ascii=False)
        other_new = json.dumps(
            dict(other_doc, ontology=[dict(other_old, description="其他概念定义")]),
            ensure_ascii=False,
        )
        from semantica_agent.modules.distillation.models import DistillationRevision
        from semantica_agent.modules.distillation.usecases import (
            _revision_digest,
            manifest_digest,
            manifest_version,
            reviewed_files,
            verify_review_evidence,
        )
        from semantica_agent.modules.semantics.models import ZoneCFile

        db.add(
            ZoneCFile(
                file_id="file_other",
                project_id="proj_kb",
                file_path=other_path,
                layer="ontology",
                template_version=1,
                yaml_content=other_orig,
                content_sha256=hashlib.sha256(other_orig.encode()).hexdigest(),
                commit_sha="base",
                updated_by=owner,
                created_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
        )
        other_files = [
            dict(
                file_path=other_path,
                operation="update",
                layer="ontology",
                template_version=1,
                base_commit="base",
                yaml_content=other_new,
                content_sha256=hashlib.sha256(other_new.encode()).hexdigest(),
            )
        ]
        other_impact = dict(
            json.loads(rev.impact_summary_json),
            changed_keys=[
                dict(kind="concept", change="modified", ref=other_ref, file_path=other_path)
            ],
            affected_entities=[other_ref],
        )
        rev2 = DistillationRevision(
            revision_id="drev_cross_target",
            proposal_id=rev.proposal_id,
            project_id="proj_kb",
            revision=2,
            base_c_commit=rev.base_c_commit,
            base_commits_json=json.dumps({other_path: "base"}, ensure_ascii=False),
            files_json=json.dumps(other_files, ensure_ascii=False),
            impact_summary_json=json.dumps(other_impact, ensure_ascii=False),
            conflicts_json="[]",
            field_pairs_json="[]",
            ambiguous_candidates_json="[]",
            clarifications_json="{}",
            pending_items_json=rev.pending_items_json,
            evidence_refs_json=rev.evidence_refs_json,
            evidence_items_json=rev.evidence_items_json,
            decision_rationale=rev.decision_rationale,
            manifest_version=manifest_version(other_files),
            manifest_sha256=manifest_digest(other_files),
            evidence_sha256="",
            edited_by_user_id=owner,
            edited_by_username="admin",
            created_at=datetime.now(UTC),
        )
        rev2.evidence_sha256 = _revision_digest(rev2, other_impact)
        db.add(rev2)
        proposal.current_revision = 2
        db.flush()
        # Prove rev2 passes manifest & evidence checks and is rejected ONLY by target binding.
        assert reviewed_files(rev2)[0][0]["file_path"] == other_path
        assert verify_review_evidence(rev2)["affected_entities"] == [other_ref]
        assert resolve(revision_id=rev2.revision_id) == manual
        proposal.current_revision = 1
        db.flush()
        assert resolve()[0]
        db.connection().exec_driver_sql("DROP TABLE project_evolution_policies")
        assert resolve() == manual
        assert db.scalar(select(Project.project_id)) == "proj_kb"


def test_budget_transitions_and_p0_floor(kb, monkeypatch):
    from semantica_agent.modules.distillation.evolution_policy import (
        mark_budget_unknown,
        reserve_project_budget,
        settle_project_budget,
    )

    pid = "proj_kb"
    with Session(kb[0].app.state.engine) as db:
        db.add(ProjectEvolutionPolicy(project_id=pid, daily_llm_call_budget=13))
        db.flush()
        owner = db.get(Project, pid).created_by

        def reserve(**kwargs):
            return reserve_project_budget(db, pid, actor_user_id=owner, **kwargs)

        def settle(ticket):
            return settle_project_budget(db, pid, actor_user_id=owner, reservation=ticket)

        first = reserve()
        second = reserve(calls=2)
        assert not reserve()
        assert mark_budget_unknown(db, pid, actor_user_id=owner, reservation=first)
        assert settle(second) and not settle(second)
        assert not reserve(is_p0=True, calls=11)
        assert reserve(is_p0=True, calls=10)
        assert not reserve(is_p0=True)
        assert settle(first) and not settle(first)
        for calls in (0, -1, 2**64):
            with pytest.raises(ValueError):
                reserve(calls=calls)
        row = db.scalars(select(ProjectDailyBudget)).one()
        assert (row.settled_calls, row.reserved_calls, row.unknown_calls) == (3, 10, 0)
        from semantica_agent.modules.distillation import evolution_policy

        class Clock(datetime):
            day_number = 1

            @classmethod
            def now(cls, tz):
                return datetime(2030, 1, cls.day_number, tzinfo=tz)

        monkeypatch.setattr(evolution_policy, "datetime", Clock)
        late = reserve()
        Clock.day_number = 2
        today = reserve()
        assert late.budget_date != today.budget_date
        assert settle(late) and not settle(late)
        assert db.get(ProjectDailyBudget, (pid, today.budget_date)).reserved_calls == 1


def test_competing_reservations_share_one_allowance(kb):
    from semantica_agent.modules.distillation.evolution_policy import reserve_project_budget

    engine = kb[0].app.state.engine
    with Session(engine) as db, db.begin():
        owner = db.get(Project, "proj_kb").created_by
        db.add(ProjectEvolutionPolicy(project_id="proj_kb", daily_llm_call_budget=11))
    ready = Barrier(2)

    def compete(_):
        with Session(engine) as db, db.begin():
            ready.wait(timeout=10)
            return bool(reserve_project_budget(db, "proj_kb", actor_user_id=owner))

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(compete, range(2))) == [False, True]


def test_live_grain_is_unique_per_table_and_scope(kb):
    with Session(kb[0].app.state.engine) as db:
        for pid in ("", " ", "a;b", "x" * 65):
            with pytest.raises(ValueError):
                authorize_evolution_scope(db, project_id=pid)
        with pytest.raises(AppError):
            authorize_evolution_scope(db, project_id="proj_kb")
        authorize_evolution_scope(
            db, project_id="proj_kb", actor_user_id=db.get(Project, "proj_kb").created_by
        )

        def declaration(key, table, state="CONFIRMED"):
            return ZoneBGrainDeclaration(
                declaration_id=key,
                project_id="proj_kb",
                batch_id="batch",
                table_fqn=table,
                scope_hash="scope",
                schema_core_hash="schema",
                grain_columns_json='["id"]',
                grain_digest="grain",
                state=state,
                confirmed_by_user_id="admin",
                confirmed_at=datetime.now(UTC),
            )

        db.add_all(
            [
                declaration("a", "db.s.a"),
                declaration("b", "db.s.b"),
                declaration("old", "db.s.a", "REVOKED"),
            ]
        )
        db.flush()
        assert db.get(ZoneBGrainDeclaration, "a").evidence_refs_json == "[]"
        db.add(declaration("duplicate", "db.s.a"))
        with pytest.raises(IntegrityError):
            db.flush()


def test_feedback_multiline_and_identifiers():
    assert checked("口径\r\n去重\r排除退票", multiline=True) == "口径\n去重\n排除退票"
    assert checked("复核\n联系 owner@example.org", multiline=True) == "复核\n联系 [已脱敏]"
    for kind, ref in (
        ("ref", "metric:air__international_passenger_ticket_total_amount"),
        ("fqn", "warehouse.sales.fact_passenger_ticket_refund_details_daily"),
        ("fqn", "warehouse.sales.Fact_Passenger_Ticket_Refund_Details_Daily"),
    ):
        assert checked(ref, identifier=kind) == ref
        for free in (ref, "说明\n" + ref, "字段=" + ref):
            with pytest.raises(AppError):
                checked(free, multiline=True)
    for ref in (
        "field:air_order.orders.pay_amount",
        "field:air_order.orders.update_time",
        "dataset:revenue.passenger_refund_orders",
        "dataset:revenue.daily_update_stats",
        "mapping:air_order.revenue",
        "metric:air__amount",
        "metric:air__orders_20260101",
    ):
        assert checked(ref, identifier="ref") == ref
    from semantica_agent.modules.distillation.feedback import redact_contacts

    structured = {
        "target_entity_ref": "metric:air__orders_20260101",
        "candidate_b_tables": ["db.s.orders_20260101"],
        "question": "2026-01-01 至 2026-02-01 的销量",
    }
    assert redact_contacts(structured) == structured
    assert redact_contacts("metric:air__orders_20260101") == "metric:air__orders_20260101"
    dirty_tables = {
        "candidate_b_tables": [
            "owner@example.org",
            "eyJabcdefghij.abcdefghijk.abcdefghijk",
            "db.s.orders_20260101",
        ]
    }
    assert redact_contacts(dirty_tables) == {
        "candidate_b_tables": ["[已脱敏]", "[已脱敏]", "db.s.orders_20260101"]
    }
    assert redact_contacts("联系 metric:air__orders_20260101@example.org") == "联系 metric:[已脱敏]"
    with pytest.raises(AppError):
        checked("eyJabcdefghij.abcdefghijk.abcdefghijk", identifier="fqn")
    for malformed in (
        "field:a.b",
        "field:a.b.c.d",
        "mapping:a__b",
        "dataset:a",
        "metric:a.b",
        "concept:order",
        "other:ns__name",
    ):
        with pytest.raises(AppError):
            checked(malformed, identifier="ref")
    for value in (
        "138 0000 0000",
        "138  0000  0000",
        "138\n0000\n0000",
        "1234-5678",
        "1234  5678",
        "1234567",
        "owner@example.org",
        "20260101@example.org",
    ):
        assert checked("联系 " + value, multiline=True) == "联系 [已脱敏]"
        assert redact_contacts("联系 " + value) == "联系 [已脱敏]"
    assert checked("tel13800000000", multiline=True) == "tel[已脱敏]"
    assert redact_contacts("tel13800000000") == "tel[已脱敏]"
    assert checked("电话_13800000000", multiline=True) == "电话_[已脱敏]"
    assert redact_contacts("电话_13800000000") == "电话_[已脱敏]"
    for kind in ("ref", "fqn"):
        with pytest.raises(AppError):
            checked("a8f1s9p5u2t6y3k7_m7x2w9g5n3r8c6j1", identifier=kind)
    for unsafe in (
        "\x00",
        "\t",
        "\x0b",
        "\x1f",
        "\x7f",
        "姓名：测试",
        "工号：1234",
        "a8f1s9p5u2t6y3k7_m7x2w9g5n3r8c6j1",
        "Bearer abc",
        "sk-example",
        "SELE\nCT * FROM orders",
        "alice,bob,123",
        "j9AqQsd08nq12GZfVJrHk3sM1vTxb0ae",
    ):
        with pytest.raises(AppError):
            checked("说明\n" + unsafe, multiline=True)


def test_correction_receipts_content_and_redaction(chat):
    client, _, path = setup(chat)
    url = path + "/corrections"

    def submit_turn(key):
        message = events(
            client.post(
                path + "/messages",
                json=dict(BODY, content="SELECT * FROM orders", client_request_id=key),
            )
        )[0]
        return dict(
            message_id=message["message_id"],
            reason="口径\r\n去重",
            expected_definition="出票\r排除退票",
        )

    payload = submit_turn("first")
    assert client.post(url, json=dict(payload, reason="口径\nBearer abc")).status_code == 422
    first = data(client.post(url, json=payload))
    assert first["registration_kind"] == "created" and first["auto_draft_triggered"]
    amended = dict(payload, reason="按旅客去重")
    merged = data(client.post(url, json=amended))
    assert merged["registration_kind"] == "merged" and not merged["auto_draft_triggered"]
    assert merged["receipt_id"] and first["receipt_id"] != merged["receipt_id"]
    for request, receipt in ((payload, first), (amended, merged)):
        assert data(client.post(url, json=request)) == dict(
            receipt, registration_kind="replayed", auto_draft_triggered=False
        )
    second = data(client.post(url, json=submit_turn("second")))
    assert first["item_id"] == merged["item_id"] != second["item_id"]
    with Session(client.app.state.engine) as db:
        row = db.get(Feedback, first["item_id"])
        assert row.content_version == row.trigger_count == 2
        assert row.details["reasons"] == ["口径\n去重", "按旅客去重"]
        assert row.details["expected_definition"] == "出票\n排除退票"
        assert "SELECT" not in row.details["question"]
        mention = db.scalar(select(Mention).where(Mention.receipt_id == first["receipt_id"]))
        assert mention.registration_kind == "created" and mention.auto_draft_triggered


def test_legacy_email_replay_and_masked_reads(chat):
    from semantica_agent.modules.distillation.feedback import digest

    client, _, path = setup(chat)
    msg = events(client.post(path + "/messages", json=BODY))[0]
    payload = dict(
        message_id=msg["message_id"],
        reason="联系 owner@example.org",
        expected_definition="排除退票",
    )
    receipt = data(client.post(path + "/corrections", json=payload))
    key = receipt["item_id"]
    with Session(client.app.state.engine) as db, db.begin():
        row = db.get(Feedback, key)
        mention = db.scalars(select(Mention).where(Mention.item_id == key)).one()
        # Historical fingerprints predate the derived review flag added after hashing.
        legacy = dict(mention.fields, reason=payload["reason"])
        legacy.pop("requires_manual_review", None)
        mention.fields = legacy
        mention.fingerprint = digest(
            row.scope_key, mention.user_id, mention.source_ref, mention.fields
        )
        mention.receipt_id = None
        row.details = dict(
            row.details,
            reason=payload["reason"],
            alternatives=[payload["reason"], "138 0000 0000", "1234-5678"],
        )
        row.details.pop("reasons")
    url = "/api/v1/distillation/kb_gamma/correction/items"
    for endpoint in (url, url + "/" + key):
        result = data(client.get(endpoint))
        assert "138 0000 0000" not in str(result) and "1234-5678" not in str(result)
        assert "owner@example.org" not in str(result) and "[已脱敏]" in str(result)
    replay = data(client.post(path + "/corrections", json=payload))
    assert (
        replay["registration_kind"] == "replayed"
        and replay["item_id"] == key
        and replay["receipt_id"]
    )
    assert data(client.post(path + "/corrections", json=payload)) == replay


def test_legacy_gap_replay_does_not_create_a_second_job(chat):
    from test_project_mcp import account, call, initialize

    from semantica_agent.modules.distillation.feedback import digest
    from semantica_agent.modules.jobs.models import BackgroundJob

    client, _, _ = setup(chat)
    url = "/mcp/kb_gamma"
    headers = initialize(client, account(client, project="kb_gamma")[0], url)
    assert not call(client, headers, url=url, query="订单口径")["isError"]
    raw = "请联系 owner@example.org 核实有效订单"

    def report():
        return call(
            client,
            headers,
            "report_knowledge_gap",
            url,
            user_question=raw,
            missing_concepts=["有效订单"],
            searched_scope="订单口径",
        )["structuredContent"]

    first = report()
    engine = client.app.state.engine
    with Session(engine) as db, db.begin():
        row = db.get(Feedback, first["gap_id"])
        mention = db.scalars(select(Mention).where(Mention.item_id == row.item_id)).one()
        job = row.job_id
        row.details = dict(row.details, question=raw)
        row.scope_key = digest(row.project_id, row.channel, row.release_id, raw, "", ["有效订单"])
        mention.fields = dict(mention.fields, question=raw)
        mention.fingerprint = digest(
            row.scope_key, mention.user_id, mention.source_ref, mention.fields
        )
        mention.receipt_id = None
    assert report() == dict(first, auto_draft_triggered=False)
    with Session(engine) as db:
        assert db.scalars(select(Feedback)).one().trigger_count == 1
        assert db.scalars(
            select(BackgroundJob.job_id).where(BackgroundJob.kind == "feedback.draft")
        ).all() == [job]
        assert db.scalars(select(Mention)).one().fields["question"] == raw


@pytest.mark.parametrize("legacy", ["new", "read", "append"])
def test_plain_turns_group_and_merged_reasons_reach_model(chat, monkeypatch, legacy):
    from semantica_agent.modules.distillation.investigation import HttpInvestigator
    from semantica_agent.modules.jobs.usecases import run_claimed_job

    client, _, path = setup(chat)
    receipts = []
    for key, reason in [("one", "按旅客去重"), ("two", "排除退票")]:
        message = events(client.post(path + "/messages", json=dict(BODY, client_request_id=key)))[0]
        receipts.append(
            data(
                client.post(
                    path + "/corrections",
                    json=dict(
                        message_id=message["message_id"],
                        reason=reason,
                        expected_definition="有效订单",
                    ),
                )
            )
        )
    assert receipts[0]["item_id"] == receipts[1]["item_id"]
    assert receipts[1]["registration_kind"] == "merged" and not receipts[1]["auto_draft_triggered"]
    expected = ["按旅客去重", "排除退票"]
    if legacy != "new":
        key = receipts[0]["item_id"]
        with Session(client.app.state.engine) as db, db.begin():
            row = db.get(Feedback, key)
            row.details = {k: v for k, v in row.details.items() if k != "reasons"}
            row.content_version = 1
            mentions = db.scalars(select(Mention).where(Mention.item_id == key)).all()
            for m in mentions:
                if m.fields["reason"] == "排除退票":
                    m.fields = dict(
                        m.fields,
                        reason="排除退票 138  0000  0000 及 138\n0000\n0000 及 1234  5678",
                    )
            expected[1] = "排除退票 [已脱敏] 及 [已脱敏] 及 [已脱敏]"
        detail = "/api/v1/distillation/kb_gamma/correction/items/" + key
        assert data(client.get(detail))["reasons"] == expected
        if legacy == "append":
            added = data(
                client.post(
                    path + "/corrections",
                    json=dict(
                        message_id=message["message_id"],
                        reason="补充核验",
                        expected_definition="有效订单",
                    ),
                )
            )
            assert added["item_id"] == key and added["registration_kind"] == "merged"
            expected.append("补充核验")
            assert data(client.get(detail))["reasons"] == expected
    captured = []

    def complete(self, **kwargs):
        body = json.loads(kwargs["request"])
        captured.append(json.loads(body["messages"][1]["content"])["reason"])
        return dict(definition="有效订单需已出票且非测试单。初版", citations=[1])

    monkeypatch.setattr(HttpInvestigator, "complete", complete)
    engine = client.app.state.engine
    with Session(engine) as db:
        job = db.get(Feedback, receipts[0]["item_id"]).job_id
    assert run_claimed_job(engine, job, settings=chat[1]) == "succeeded"
    assert captured and captured[0].splitlines() == expected


def test_mcp_gap_preserves_dates_and_separates_redacted_questions(chat):
    from test_project_mcp import account, call, initialize

    client, _, _ = setup(chat)
    url = "/mcp/kb_gamma"
    token = account(client, project="kb_gamma")[0]

    def report(q):
        headers = initialize(client, token, url)
        assert not call(client, headers, url=url, query="销量口径")["isError"]
        return call(
            client,
            headers,
            "report_knowledge_gap",
            url,
            user_question=q,
            missing_concepts=["销量"],
            searched_scope="销量口径",
        )["structuredContent"]

    jan = report("2026-01-01 的销量")
    feb = report("2026-02-01 的销量")
    assert jan["gap_id"] != feb["gap_id"]
    assert jan["auto_draft_triggered"] and feb["auto_draft_triggered"]

    alice = report("请联系 alice@example.com 核实销量")
    bob = report("请联系 bob@example.com 核实销量")
    alice_replay = report("请联系 alice@example.com 核实销量")
    assert alice["gap_id"] != bob["gap_id"]
    assert alice["auto_draft_triggered"] and bob["auto_draft_triggered"]
    assert alice_replay["gap_id"] == alice["gap_id"] and not alice_replay["auto_draft_triggered"]

    with Session(client.app.state.engine) as db:
        assert db.get(Feedback, jan["gap_id"]).details["question"] == "2026-01-01 的销量"
        assert db.get(Feedback, feb["gap_id"]).details["question"] == "2026-02-01 的销量"
        assert "alice@example.com" not in db.get(Feedback, alice["gap_id"]).details["question"]
        assert "bob@example.com" not in db.get(Feedback, bob["gap_id"]).details["question"]
