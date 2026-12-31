"""Public prose, physical SQL and task-wide synthesis failure boundaries."""

from datetime import timedelta

import pytest
from sqlalchemy import select
from test_verified_variant_evidence import verified
from test_zone_b_publication import warehouse as warehouse

from semantica_agent.modules.distillation import synthesis_draft
from semantica_agent.modules.distillation import synthesis_worker as worker
from semantica_agent.modules.distillation.evidence_ledger import Run, create
from semantica_agent.modules.distillation.native_plan import NativePlan
from semantica_agent.modules.distillation.sql_variant_admission import PinnedZoneBCatalog
from semantica_agent.modules.jobs import usecases as jobs
from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.semantics.extensions import rule_has_expression
from semantica_agent.modules.semantics.native import (
    BusinessRule,
    Invalid,
    Ontology,
    _check_business_text,
    index_document,
)
from semantica_agent.semantic_audit.public_text import (
    unsafe_business_formula,
    unsafe_public_text,
)

NOTE = "时间过滤: 继承外层 WHERE 的时间范围条件"


@pytest.mark.parametrize(
    "text",
    [
        NOTE,
        "继承外层 WHERE 的时间范围条件",
        "Values from completed steps",
        "From completed steps",
        "Items where processing is complete",
        "Items where processing has finished",
        "Daily update at midnight",
        "Record create timestamp semantics",
        "Items that join the group",
        "Exclude soft-delete items",
        "Alert on sudden drop",
        "Changes alter the result",
        "The union of two sets",
        "Select active items",
        "Mention SELECT in prose",
        "说明 SELECT 的含义",
    ],
)
def test_keywords_in_prose(text):
    assert not unsafe_public_text(text)
    assert not rule_has_expression(text)
    _check_business_text("description", text)


@pytest.mark.parametrize(
    "text",
    [
        "SELECT * FROM t",
        "SELECT a FROM t",
        "SELECT a, b FROM t",
        "SELECT DISTINCT x",
        "SELECT NULL result",
        "SELECT total_amount item_alias",
        "SELECT x y",
        "SELECT col",
        "SELECT 1",
        "SELECT SUM(x)",
        "SELECT x AS y",
        "SELECT x y FROM t",
        "WHERE status = 1",
        "WHERE is_active",
        "WHERE NOT active",
        "WHERE NOT (a = 1)",
        "WHERE a IN (1, 2)",
        "WHERE a IS NULL",
        "WHERE a > 0",
        "WHERE a AND b",
        "WHERE `a`",
        "WHERE t.c",
        "FROM db.tbl",
        "FROM t WHERE a",
        "FROM t JOIN u",
        "FROM t AS x",
        "FROM `t`",
        "FROM (SELECT x)",
        "LEFT JOIN t ON a = b",
        "JOIN t ON a = b",
        "JOIN t AS u USING (x)",
        "CROSS JOIN t",
        "INSERT INTO t",
        "UPDATE t SET a = 1",
        "DELETE FROM t",
        "DROP TABLE t",
        "ALTER TABLE t",
        "CREATE TABLE t",
        "CREATE OR REPLACE TEMPORARY VIEW v",
        "UNION SELECT a",
        "UNION ALL SELECT a",
        "zx COLLATE utf8_bin",
        'COLLATE "C"',
        "gross-net AS margin",
        "CASE WHEN a THEN b END",
        "SELECT/*comment*/a FROM t",
        "DROP/**/TABLE t",
        "WHERE a BETWEEN b AND c",
        "WHERE a LIKE 'x'",
        "a - b",
        "col_1-col_2",
        "COUNT(*)",
        "CAST(a AS INT)",
    ],
)
def test_sql_is_private(text):
    assert unsafe_public_text(text)
    assert rule_has_expression(text)
    if text.startswith("SELECT") or text.startswith("COLLATE"):
        assert unsafe_business_formula(text)
    if text.startswith("SELECT"):
        with pytest.raises(Invalid):
            _check_business_text("description", text)


def test_business_rule_and_ontology_reject_sql_aliases():
    with pytest.raises(ValueError):
        BusinessRule(
            ref="rule:orders__alias",
            display_name="Alias",
            description="SELECT total_amount item_alias",
            scope="all",
            concept_refs=["concept:orders__item"],
        )
    with pytest.raises(ValueError):
        BusinessRule(
            ref="rule:orders__sub",
            display_name="Sub",
            description="gross-net AS margin",
            scope="all",
            concept_refs=["concept:orders__item"],
        )
    doc = Ontology.model_validate(
        {
            "version": "0.3.0.dev0",
            "name": "orders",
            "description": "Orders domain",
            "ontology": [
                {
                    "concept": "OrderCode",
                    "type": "ValueType",
                    "extends": ["String"],
                    "description": "Order code",
                    "annotations": {
                        "semantica": {
                            "schema_version": 1,
                            "ref": "concept:orders__item",
                            "display_name": "Order Code",
                        }
                    },
                }
            ],
            "annotations": {
                "semantica": {
                    "schema_version": 1,
                    "scenarios": [
                        {
                            "ref": "scenario:orders__bad",
                            "display_name": "Bad scenario",
                            "description": "SELECT total_amount item_alias",
                            "concept_refs": ["concept:orders__item"],
                            "metric_groups": [
                                {"name": "core", "metrics": ["metric:orders__rev"]}
                            ],
                        }
                    ],
                }
            },
        }
    )
    with pytest.raises(Invalid):
        index_document(doc, set())


@pytest.mark.parametrize("scope, kind", [("当前版本", "pending_metric"), ("历史版本", "metric")])
def test_filter_note_keeps_metric(scope, kind):
    # An uncompiled same-scope condition still requires binding. A sibling in
    # a separate scope must not prevent execution of the verified variant.
    lines = ["SUM(x)", "Table: db.t", "Grain: k", "flag = 1", "标记: `flag`", "- " + NOTE]
    claims = [
        verified(role, text, line, target="合计", unit="个", applicable_scope="当前版本")
        for line, (role, text) in enumerate(
            zip(
                ("formula", "definition", "definition", "filter", "definition"),
                lines[:-1],
                strict=True,
            ),
            1,
        )
    ]
    claims.append(
        verified("filter", NOTE, 6, raw=lines[-1], target="合计", unit="个", applicable_scope=scope)
    )
    catalog = PinnedZoneBCatalog.from_tables(
        [dict(table_fqn="cat.db.t", grain_candidates=["k"], columns=["k", "x", "flag"])],
        b_snapshot_ref="snapshot",
    )
    plan = NativePlan(
        {}, claims, True, zone_b_catalog=catalog, document_texts={("a", "v1"): "\n".join(lines)}
    )
    plan.build()
    assert not plan.review_blockers
    assert plan.assets[claims[0].ref].kind == kind
    assert not claims[-1].blocker_code


@pytest.fixture
def barrier(warehouse):
    client, _, factory, _ = warehouse
    settings, engine = client.app.state.settings, client.app.state.engine
    with factory.begin() as db:

        def add(target, project="proj_dw", task="task"):
            run = create(
                db,
                user_id="user",
                task_id=task,
                target=target,
                source="migration",
                frozen=dict(project_id=project, project_type="warehouse"),
            )
            run.phase = "merged"
            return run

        add("a")
        add("b")
        add("proposed").proposal_id = "existing"
        blocked = add("blocked")
        blocked.phase, blocked.blocker = "blocked", "existing"
        add("other_task", task="other")
        add("other_project", project="other")
        jid = worker.trigger_task_barrier(
            db, project_id="proj_dw", task_id="task", user_id="user", settings=settings
        )
        db.get(BackgroundJob, jid).max_attempts = 2
    return engine, settings, factory, jid


def assert_runs_stay_merged(db):
    runs = {r.target: r for r in db.scalars(select(Run))}
    for key in ("a", "b"):
        run = runs[key]
        assert (run.phase, run.proposal_id, run.blocker, run.version) == ("merged", None, None, 1)
    assert runs["proposed"].proposal_id == "existing"
    assert runs["blocked"].blocker == "existing"
    for key in ("proposed", "other_project", "other_task"):
        assert (runs[key].phase, runs[key].blocker) == ("merged", None)
    assert all(r.version == 1 for r in runs.values())


def test_barrier_logs_sanitized_metadata_and_keeps_runs_retriggerable(barrier, monkeypatch, caplog):
    engine, settings, factory, jid = barrier
    # Alembic's fileConfig disables loggers created before the test database.
    monkeypatch.setattr(worker.logger, "disabled", False)
    monkeypatch.setattr(worker.logger, "handlers", [caplog.handler])

    def fail(db, run, **kwargs):
        run.proposal_id = "rolled-back"
        db.flush()
        raise RuntimeError("sensitive SELECT secret_col FROM private_tbl")

    monkeypatch.setattr(synthesis_draft, "materialize", fail)
    for last in (False, True):
        job = jobs.claim_job(engine, jid)
        result = worker.execute(engine, settings, job)
        assert result.error_code == "SYNTHESIS_BARRIER_FAILED"
        with factory() as db:
            row = db.get(BackgroundJob, jid)
            assert row.state == ("failed" if last else "pending_dispatch")
            assert (
                row.error_message == result.error_message
                and "secret_col" not in row.error_message
                and "sensitive" not in row.error_message
            )
            assert row.lease_token is None and row.lease_until is None
            assert_runs_stay_merged(db)
    # Sanitized structured error logs preserve identifiers, exc_type, and code location
    # without leaking raw exception text or tracebacks (S01 logging contract).
    assert any(
        not record.exc_info
        and jid in record.getMessage()
        and "RuntimeError" in record.getMessage()
        and "location=" in record.getMessage()
        and "secret_col" not in record.getMessage()
        and "sensitive" not in record.getMessage()
        for record in caplog.records
    )
    # Wave F3 recovery contract: exhausted barrier leaves healthy runs merged and retriggerable.
    with factory.begin() as db:
        retriggered = worker.trigger_task_barrier(
            db, project_id="proj_dw", task_id="task", user_id="user", settings=settings
        )
        assert retriggered and retriggered != jid


def test_expired_barrier_is_fenced_and_retriggerable(barrier, monkeypatch):
    engine, settings, factory, jid = barrier
    job = jobs.claim_job(engine, jid)
    with factory.begin() as db:
        row = db.get(BackgroundJob, jid)
        row.max_attempts = row.attempt
        row.lease_until = job.lease_until - timedelta(minutes=2)

    def fail(*args):
        raise RuntimeError("sensitive_detail")

    monkeypatch.setattr(worker, "_execute_barrier", fail)
    assert worker.execute(engine, settings, job).error_code == worker.LEASE_LOST
    with factory() as db:
        assert db.get(BackgroundJob, jid).state == "running"
        assert_runs_stay_merged(db)
    result = jobs.scan_and_recover_jobs(
        engine, lambda _: False, settings=settings, job_filter=BackgroundJob.job_id == jid
    )
    assert result.marked_failed == 1
    with factory.begin() as db:
        assert db.get(BackgroundJob, jid).state == "failed"
        assert_runs_stay_merged(db)
        retriggered = worker.trigger_task_barrier(
            db, project_id="proj_dw", task_id="task", user_id="user", settings=settings
        )
        assert retriggered and retriggered != jid
