import json
import re
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from semantica_agent.modules.builds.models import Build, CurrentRelease
from semantica_agent.modules.distillation.sql_variant_admission import (
    AdmittedSqlVariant,
    PinnedTableProof,
    PinnedZoneBCatalog,
    SqlVariantEvidence,
    prove_sql_variant,
    rewrite_physical_to_logical,
    stable_variant_metric_ref,
)
from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.warehouse.models import (
    DtbPullBatch,
    DtbPullConfig,
    ZoneBTableSnapshot,
)

SNAPSHOT = "b-snapshot-01"
TABLE = "dw.dm_orders_d"


def catalog(*, columns=None, grains=None, tables=None):
    rows = tables or [
        PinnedTableProof(
            table_fqn=f"hive.{TABLE}",
            columns=columns or ["order_id", "buyer_group", "net_profit_amt", "biz_date"],
            grain_candidates=(
                [["order_id"], ["buyer_group", "biz_date"]] if grains is None else grains
            ),
        )
    ]
    return PinnedZoneBCatalog.from_tables(rows, b_snapshot_ref=SNAPSHOT)


def evidence(formula="SUM(net_profit_amt)", **kwargs):
    values = dict(
        domain="sales",
        metric_name="net_profit",
        formula=formula,
        source_table=TABLE,
        grain_columns=["order_id"],
    )
    values.update(kwargs)
    return SqlVariantEvidence(**values)


def codes(result):
    return [blocker.code for blocker in result.blockers]


@pytest.mark.parametrize("prefix", ["", "db.tbl."])
@pytest.mark.parametrize(
    "sql",
    [
        "SUM(col_a * col_b)",
        "SUM(col_a + col_b)",
        "SUM(CASE WHEN flag = 'X' THEN col_a ELSE 0 END + col_b + col_c * col_d)",
        "SUM(col_a / NULLIF(col_b, 0))",
        "AVG(COALESCE(col_a * col_b, 0))",
    ],
)
def test_single_table_variant_round_trip(sql, prefix):
    from semantica_agent.modules.semantics.scoped import formula

    fields = ["flag", "col_a", "col_b", "col_c", "col_d"]
    physical = re.sub(r"\b(flag|col_[a-d])\b", prefix + r"\1", sql)
    table = PinnedTableProof(table_fqn="cat.db.tbl", columns=fields, grain_candidates=[["flag"]])
    source = evidence(physical, source_table="db.tbl", grain_columns=["flag"])
    result = prove_sql_variant(source, catalog(tables=[table]))
    assert result.is_admitted, result.blockers
    assert result.admitted.logical_formula == sql
    assert formula(sql, {}, fields, "sql") == set()


@pytest.mark.parametrize("sql", ["SUM(DISTINCT col_a)", "COUNT(DISTINCT col_a)"])
def test_distinct_evidence_cannot_be_rewritten(sql):
    with pytest.raises(ValueError):
        rewrite_physical_to_logical(sql)
    assert not prove_sql_variant(evidence(sql), catalog(columns=["col_a"], grains=[])).is_admitted


def test_whitespace_formula_is_rejected_before_compiler_checks():
    for blank, reason in (
        (" ", ""),
        ("\t\r\n", ""),
        ("\x0b", "control"),
        ("\u00a0", "compatibility"),
    ):
        with pytest.raises(ValueError, match="expression is empty"):
            rewrite_physical_to_logical(blank)
        proof = prove_sql_variant(evidence(blank), catalog())
        assert codes(proof) == ["FORMULA_REJECTED"]
        assert (reason or "expression is empty") in proof.blockers[0].message


@pytest.mark.parametrize(
    "sql",
    [
        "SUM(CASE WHEN flag = 'X' THEN col_a ELSE 1 END)",
        "SUM(CASE WHEN flag = 'X' THEN col_a ELSE col_b END)",
        "SUM(CASE WHEN flag = 'X' THEN col_a END)",
    ],
)
def test_conditional_case_requires_explicit_zero_else(sql):
    with pytest.raises(ValueError):
        rewrite_physical_to_logical(sql)
    result = prove_sql_variant(
        evidence(sql),
        catalog(columns=["flag", "col_a", "col_b"], grains=[]),
    )
    assert not result.is_admitted
    assert "FORMULA_UNSUPPORTED" in codes(result)


def test_sum_formula_is_admitted_with_default_logical_names():
    result = prove_sql_variant(evidence(), catalog())

    assert result.is_admitted
    assert isinstance(result.admitted, AdmittedSqlVariant)
    assert result.admitted.logical_formula == "SUM(net_profit_amt)"
    assert result.admitted.source_table_fqn == "hive.dw.dm_orders_d"
    assert result.admitted.logical_fields == {
        "net_profit_amt": "net_profit_amt",
        "order_id": "order_id",
    }
    assert result.admitted.grain_columns == ["order_id"]


def test_sum_case_in_clause_is_admitted_and_rewrites_qualifier():
    result = prove_sql_variant(
        evidence(
            "SUM(CASE WHEN dw.dm_orders_d.buyer_group IN ('A', 'B') "
            "THEN dw.dm_orders_d.net_profit_amt ELSE 0 END)"
        ),
        catalog(),
    )

    assert result.is_admitted
    assert result.admitted.logical_formula == (
        "SUM(CASE WHEN buyer_group IN ('A', 'B') THEN net_profit_amt ELSE 0 END)"
    )
    assert set(result.admitted.logical_fields) == {
        "buyer_group",
        "net_profit_amt",
        "order_id",
    }


@pytest.mark.parametrize(
    ("source", "code"),
    [("", "SOURCE_UNSPECIFIED"), ("订单明细", "SOURCE_LOGICAL_ONLY")],
)
def test_missing_physical_source_is_distinct_from_rejected_source(source, code):
    result = prove_sql_variant(evidence(source_table=source), catalog())
    assert codes(result) == [code]
    assert result.outcome.value == "missing_metadata"


def test_three_part_and_unique_two_part_table_resolution():
    exact = prove_sql_variant(evidence(source_table="hive.dw.dm_orders_d"), catalog())
    unique = prove_sql_variant(evidence(source_table="dw.dm_orders_d"), catalog())

    assert exact.is_admitted and unique.is_admitted
    assert exact.admitted.source_table_fqn == unique.admitted.source_table_fqn


@pytest.mark.parametrize("deep", [False, True])
def test_catalog_lookup_is_pinned_ordered_and_independent_of_prior_lookups(deep):
    tables = [
        PinnedTableProof(table_fqn=f"{prefix}.{TABLE}", columns=["Order_ID"])
        for prefix in ("hive", "lake")
    ]
    for order in (tables, tables[::-1]):
        pinned = catalog(tables=order)
        before, key = pinned.model_dump(), hash(pinned)
        pinned.table_candidates(TABLE).clear()
        assert pinned.resolve_table(TABLE.upper()).code == "TABLE_AMBIGUOUS"
        assert pinned.table_candidates(TABLE) == list(pinned.tables)
        first = pinned.tables[0]
        assert pinned.resolve_table(first.table_fqn.upper()) is first
        assert first.exact_column_name("ORDER_ID") == "Order_ID"
        reduced = pinned.model_copy(deep=deep, update={"tables": (first,)})
        denied = reduced.model_copy(
            deep=deep, update={"excluded_tables": (pinned.tables[1].table_fqn,)}
        )
        assert reduced.resolve_table(TABLE) is first
        assert denied.resolve_table(TABLE).code == "TABLE_POLICY_DENIED"
        assert denied.resolve_table(first.table_fqn) is denied.tables[0]
        assert denied.resolve_table(pinned.tables[1].table_fqn).code == "TABLE_POLICY_DENIED"
        renamed = first.model_copy(deep=deep, update={"raw_columns": ("ORDER_ID",)})
        assert renamed.exact_column_name("order_id") == "ORDER_ID"
        moved = renamed.model_copy(
            deep=deep, update={"columns": ("other",), "raw_columns": ("Other",)}
        )
        with pytest.raises(ValueError):
            moved.exact_column_name("order_id")
        assert moved.exact_column_name("other") == "Other"
        assert pinned.model_dump() == before and hash(pinned) == key


def test_corrupt_column_collections_are_rejected_as_invalid_pinned_metadata():
    for value in (None, False, 17, {}, [], "x", [{"column_name": None}]):
        with pytest.raises(ValueError, match="invalid pinned columns"):
            catalog(tables=[dict(table_fqn=f"hive.{TABLE}", columns_json=json.dumps(value))])


def test_raw_casing_and_partition_qualifiers_cannot_rebind_a_pinned_column():
    schema = dict(table_fqn=f"hive.{TABLE}", columns=["order_id", "net_profit_amt"])
    for change in (
        dict(raw_columns=["Order_ID", "other.Net_Profit_Amt"]),
        dict(raw_columns=["Order_ID", " Net_Profit_Amt "]),
        dict(columns=["order_id", "other.net_profit_amt"]),
        dict(partition_columns=["other.order_id"]),
        dict(partition_columns=[f"lake.{TABLE}.order_id"]),
    ):
        with pytest.raises(ValueError):
            PinnedTableProof(**(schema | change))
        with pytest.raises(ValueError):
            catalog(tables=[schema | change])
    raw = ["Order_ID", "Net_Profit_Amt"]
    for qualifier in ("dm_orders_d", TABLE, f"hive.{TABLE}"):
        table = PinnedTableProof(
            **schema, raw_columns=raw, partition_columns=[f"{qualifier}.Order_ID"]
        )
        assert table.partition_columns == ("order_id",)
        assert [table.exact_column_name(c) for c in table.columns] == raw


def test_table_not_found_ambiguous_and_formula_table_mismatch():
    missing = prove_sql_variant(evidence(source_table="dw.missing_table"), catalog())
    ambiguous = prove_sql_variant(
        evidence(source_table="dw.dm_orders_d"),
        catalog(
            tables=[
                PinnedTableProof(
                    table_fqn="hive.dw.dm_orders_d",
                    columns=["net_profit_amt", "order_id"],
                    grain_candidates=[["order_id"]],
                ),
                PinnedTableProof(
                    table_fqn="lake.dw.dm_orders_d",
                    columns=["net_profit_amt", "order_id"],
                    grain_candidates=[["order_id"]],
                ),
            ]
        ),
    )
    mismatch = prove_sql_variant(
        evidence("SUM(other.dm_orders_d.net_profit_amt)"),
        catalog(),
    )

    assert codes(missing) == ["TABLE_NOT_FOUND"]
    assert codes(ambiguous) == ["TABLE_AMBIGUOUS"]
    assert codes(mismatch) == ["TABLE_MISMATCH"]


@pytest.mark.parametrize(
    ("location", "columns", "formula", "kwargs"),
    [
        (location, columns + extra, "SUM(net_profit_amt)", arguments)
        for location, columns, name, arguments in (
            ("formula", ["order_id"], "net_profit_amt", {}),
            (
                "filter",
                ["order_id", "net_profit_amt"],
                "buyer_group",
                {"required_filters": ["buyer_group = 'A'"]},
            ),
            (
                "dimension",
                ["order_id", "net_profit_amt"],
                "biz_date",
                {"dimension_columns": ["biz_date"]},
            ),
            ("grain", ["net_profit_amt", "order_id"], "biz_date", {"grain_columns": ["biz_date"]}),
        )
        for extra in ([], [name, name.upper()])
    ],
)
def test_missing_and_case_ambiguous_columns_are_blocked(location, columns, formula, kwargs):
    result = prove_sql_variant(
        evidence(formula, **kwargs),
        catalog(columns=columns, grains=[["order_id"]]),
    )

    expected = (
        "COLUMN_AMBIGUOUS"
        if len(columns) != len({column.casefold() for column in columns})
        else "COLUMN_NOT_FOUND"
    )
    if location == "dimension" and expected == "COLUMN_NOT_FOUND":
        assert result.is_admitted
    else:
        assert any(
            blocker.location == location and blocker.code == expected for blocker in result.blockers
        )


def test_grain_requires_explicit_exact_candidate_and_accepts_any_candidate():
    absent = prove_sql_variant(
        SqlVariantEvidence(
            domain="sales",
            metric_name="net_profit",
            formula="SUM(net_profit_amt)",
            source_table=TABLE,
        ),
        catalog(grains=[["order_id"], ["buyer_group", "biz_date"]]),
    )
    second = prove_sql_variant(
        evidence(grain_columns=["buyer_group", "biz_date"]),
        catalog(grains=[["order_id"], ["buyer_group", "biz_date"]]),
    )
    wrong = prove_sql_variant(
        evidence(grain_columns=["order_id", "biz_date"]),
        catalog(grains=[["order_id"], ["buyer_group", "biz_date"]]),
    )

    assert "GRAIN_UNPROVEN" in codes(absent)
    assert second.is_admitted
    assert "GRAIN_MISMATCH" in codes(wrong)


@pytest.mark.parametrize("columns", [[], ["ORDER_ID", "order_id"]])
def test_empty_grain_candidates_never_authorize_sql(columns):
    result = prove_sql_variant(evidence(grain_columns=columns), catalog(grains=[]))
    assert not result.is_admitted
    assert codes(result) == ["B_GRAIN_MISSING"]
    assert result.outcome.value == "missing_metadata"


def test_malformed_grain_cannot_become_a_proof_or_a_metadata_fallback():
    for malformed in (
        "",
        " ",
        "not a column",
        ".order_id",
        "foreign.order_id",
        f"lake.{TABLE}.order_id",
    ):
        for candidates in ([malformed], ["order_id", malformed], [malformed, "order_id"]):
            pinned = catalog(grains=[candidates])
            proof = prove_sql_variant(evidence(), pinned)
            assert proof.outcome.value == "unsafe_or_ambiguous"
            assert not proof.is_admitted and any(b.location == "grain" for b in proof.blockers)
    for qualifier in ("dm_orders_d", TABLE, f"hive.{TABLE}"):
        proof = prove_sql_variant(evidence(), catalog(grains=[[f"{qualifier}.Order_ID"]]))
        assert proof.is_admitted and proof.admitted.grain_columns == ["order_id"]


@pytest.mark.parametrize(
    ("columns", "grain_columns", "expected"),
    [
        (["net_profit_amt", "order_id"], ["missing_id"], "COLUMN_NOT_FOUND"),
        (["net_profit_amt", "order_id", "ORDER_ID"], ["order_id"], "COLUMN_AMBIGUOUS"),
    ],
)
def test_empty_grain_candidates_still_prove_explicit_grain(columns, grain_columns, expected):
    result = prove_sql_variant(
        evidence(grain_columns=grain_columns), catalog(columns=columns, grains=[])
    )

    assert expected in codes(result)


def test_nonempty_grain_candidates_still_require_exact_grain():
    absent = prove_sql_variant(evidence(grain_columns=[]), catalog(grains=[["order_id"]]))
    mismatched = prove_sql_variant(
        evidence(grain_columns=["biz_date"]), catalog(grains=[["order_id"]])
    )
    mixed = prove_sql_variant(
        evidence(grain_columns=["biz_date", "missing_key"]),
        catalog(columns=["net_profit_amt", "order_id", "biz_date"], grains=[["order_id"]]),
    )

    assert "GRAIN_UNPROVEN" in codes(absent)
    assert "GRAIN_MISMATCH" in codes(mismatched)
    assert "GRAIN_MISMATCH" in codes(mixed)
    assert mixed.outcome.value == "unsafe_or_ambiguous"


def test_multiple_distinct_source_tables_are_p0_blocked():
    both_resolved = prove_sql_variant(
        evidence(source_tables=[TABLE, "dw.dm_returns_d"]),
        catalog(
            tables=[
                PinnedTableProof(
                    table_fqn=f"hive.{TABLE}",
                    columns=["order_id", "net_profit_amt"],
                    grain_candidates=[["order_id"]],
                ),
                PinnedTableProof(
                    table_fqn="hive.dw.dm_returns_d",
                    columns=["order_id", "net_profit_amt"],
                    grain_candidates=[["order_id"]],
                ),
            ]
        ),
    )
    missing_second = prove_sql_variant(
        evidence(source_tables=[TABLE, "dw.dm_returns_d"]),
        catalog(),
    )

    assert codes(both_resolved) == ["MULTI_SOURCE_UNSUPPORTED"]
    assert codes(missing_second) == ["MULTI_SOURCE_UNSUPPORTED", "TABLE_NOT_FOUND"]


@pytest.mark.parametrize(
    "formula",
    [
        "SUM(net_profit_amt); DROP TABLE dw.dm_orders_d",
        "SUM(net_profit_amt) -- hidden comment",
        "SUM((SELECT net_profit_amt FROM dw.dm_orders_d))",
        "SUM(net_profit_amt) SELECT 1",
        "MEDIAN(net_profit_amt)",
    ],
)
def test_formula_injection_comments_subqueries_multistatements_and_unknown_aggregates_are_rejected(
    formula,
):
    result = prove_sql_variant(evidence(formula), catalog())

    assert not result.is_admitted
    assert result.blockers[0].location == "formula"
    expected = "FORMULA_UNSUPPORTED" if formula.startswith("MEDIAN") else "FORMULA_REJECTED"
    assert result.blockers[0].code == expected


def test_filter_injection_and_subquery_are_rejected():
    for predicate in [
        "buyer_group = 'A'; DROP TABLE dw.dm_orders_d",
        "buyer_group = 'A' -- comment",
        "buyer_group IN (SELECT buyer_group FROM dw.dm_orders_d)",
    ]:
        result = prove_sql_variant(evidence(required_filters=[predicate]), catalog())
        assert any(blocker.code == "FILTER_REJECTED" for blocker in result.blockers)


def test_explanatory_note_is_preserved_without_becoming_a_predicate():
    result = prove_sql_variant(
        evidence(
            required_filters=["buyer_group = 'A'"],
            explanatory_notes=[">=90% fixed"],
        ),
        catalog(),
    )

    assert result.is_admitted
    assert result.admitted.required_filters == ["buyer_group = 'A'"]
    assert result.admitted.explanatory_notes == [">=90% fixed"]
    assert ">=90% fixed" not in result.admitted.required_filters


def test_stable_variant_metric_ref_is_deterministic_and_filter_sensitive():
    first = stable_variant_metric_ref("Sales Domain", "Net Profit", ["buyer_group = 'A'"])
    same = stable_variant_metric_ref("Sales Domain", "Net Profit", ["buyer_group = 'A'"])
    different = stable_variant_metric_ref("Sales Domain", "Net Profit", ["buyer_group = 'B'"])

    assert first == same
    assert first != different
    assert first.startswith("metric:sales_domain_")
    assert len(first) <= 160


def test_rewrite_physical_to_logical_supports_override_and_rejects_unrelated_qualifier():
    rewritten = rewrite_physical_to_logical(
        "SUM(dw.dm_orders_d.net_profit_amt)",
        "hive.dw.dm_orders_d",
        {"net_profit_amt": "profit"},
    )

    assert rewritten == "SUM(profit)"
    with pytest.raises(ValueError, match="qualifier"):
        rewrite_physical_to_logical("SUM(other.dm_orders_d.net_profit_amt)", "hive.dw.dm_orders_d")


def _batch(
    batch_id,
    project_id,
    status="imported",
    *,
    created_at=None,
    finished_at=None,
    scope_hash="scope",
):
    now = created_at or datetime.now(UTC)
    return DtbPullBatch(
        batch_id=batch_id,
        project_id=project_id,
        trigger_mode="manual",
        triggered_by_user_id="user-test",
        status="succeeded",
        current_stage="import",
        scope_snapshot_json="{}",
        scope_hash=scope_hash,
        snapshot_status=status,
        deadline_at=now,
        started_at=now,
        finished_at=finished_at or now,
        created_at=now,
        updated_at=now,
    )


def _config(project_id, *, baseline_pending=False, scope_hash="scope", approved_scope_hash=None):
    now = datetime.now(UTC)
    return DtbPullConfig(
        project_id=project_id,
        enabled=True,
        baseline_pending=baseline_pending,
        approved_scope_hash=approved_scope_hash if approved_scope_hash is not None else scope_hash,
        scope_hash=scope_hash,
        catalog_whitelist_json='["hive"]',
        cron_expr="0 2 * * *",
        timezone="UTC",
        created_at=now,
        updated_at=now,
    )


def _build(project_id, b_version, release_id="release-1"):
    return Build(
        job_id=f"job-{release_id}",
        project_id=project_id,
        trigger_reason="test",
        manifest="{}",
        stage="published",
        graph_total=0,
        chunk_total=0,
        graph_count=0,
        chunk_count=0,
        release_id=release_id,
        b_version=b_version,
    )


@contextmanager
def _committed(*rows):
    engine = create_engine("sqlite://")
    for model in (
        Project,
        BackgroundJob,
        DtbPullConfig,
        DtbPullBatch,
        ZoneBTableSnapshot,
        Build,
        CurrentRelease,
    ):
        model.__table__.create(engine)
    with Session(engine) as db:
        db.add_all(rows)
        db.commit()
        yield db


def _table(snapshot_id, project_id, batch_id, fqn, policy="queryable"):
    return ZoneBTableSnapshot(
        snapshot_table_id=snapshot_id,
        project_id=project_id,
        batch_id=batch_id,
        catalog_name="hive",
        database_name="dw",
        table_name=fqn.rsplit(".", 1)[-1],
        table_fqn=fqn,
        query_policy=policy,
        columns_json=json.dumps([
            dict(column_name=name, data_type="BIGINT", partition_status="non_partition")
            for name in ("order_id", "net_profit_amt")
        ]),
        grain_candidates_json=json.dumps(["order_id"]),
        b1_ossie_yaml="{}",
        b1_sha256="a" * 64,
        schema_core_hash="b" * 64,
        schema_meta_hash="c" * 64,
        created_at=datetime.now(UTC),
    )


@pytest.mark.parametrize("damage", ["name", "duplicate", "missing_type"])
def test_formal_snapshot_rejected_before_sql_admission(damage):
    table = _table("orders", "project-a", SNAPSHOT, "hive.dw.dm_orders_d")
    with _committed(_config("project-a"), _batch(SNAPSHOT, "project-a"), table) as db:
        pinned = PinnedZoneBCatalog.from_session(db, "project-a", SNAPSHOT)
        assert prove_sql_variant(evidence(), pinned).is_admitted
        columns = json.loads(table.columns_json)
        if damage == "name":
            for column in columns:
                column["name"] = column.pop("column_name")
        elif damage == "duplicate":
            columns.append(columns[0])
        else:
            columns[0].pop("data_type")
        table.columns_json = json.dumps(columns)
        db.flush()
        with pytest.raises(ValueError):
            PinnedZoneBCatalog.from_session(db, "project-a", SNAPSHOT)


def test_delivery_order_uses_successful_completion_before_creation():
    from semantica_agent.modules.warehouse.publication import latest_delivered_batch

    start = datetime(2025, 1, 1, tzinfo=UTC)
    failed = _batch("failed", "project-a", created_at=start + timedelta(days=3))
    failed.status = "failed"
    with _committed(
        _config("project-a"), failed,
        _batch(SNAPSHOT, "project-a", created_at=start, finished_at=start + timedelta(days=2)),
        _batch("later-start", "project-a", created_at=start + timedelta(days=1)),
        _table("winner", "project-a", SNAPSHOT, "hive.dw.orders"),
    ) as db:
        assert latest_delivered_batch(db, "project-a").batch_id == SNAPSHOT
        assert PinnedZoneBCatalog.from_session(db, "project-a", SNAPSHOT).tables
        with pytest.raises(ValueError, match="stale"):
            PinnedZoneBCatalog.from_session(db, "project-a", "later-start")


def test_from_session_is_snapshot_and_project_isolated_and_read_only():
    with _committed(
        _config("project-a"),
        _batch(SNAPSHOT, "project-a"),
        _batch("old-snapshot", "project-a", status="staged_readonly"),
        _batch("staged-snapshot", "project-a", status="staged_readonly"),
        _table("included", "project-a", SNAPSHOT, "hive.dw.dm_orders_d"),
        _table("lineage", "project-a", SNAPSHOT, "hive.dw.dm_lineage_d", "lineage_only"),
        _table("old", "project-a", "old-snapshot", "hive.dw.dm_old_d"),
        _table("staged", "project-a", "staged-snapshot", "hive.dw.dm_staged_d"),
        _table("other-project", "project-b", SNAPSHOT, "hive.dw.dm_other_d"),
    ) as db:
        before = db.query(ZoneBTableSnapshot).count()
        pinned = PinnedZoneBCatalog.from_session(db, "project-a", SNAPSHOT)
        after = db.query(ZoneBTableSnapshot).count()

    assert pinned.b_snapshot_ref == SNAPSHOT
    assert [table.table_fqn for table in pinned.tables] == ["hive.dw.dm_orders_d"]
    assert before == after


def test_pinned_catalog_and_table_are_immutable_and_project_scoped():
    first = PinnedTableProof(
        table_fqn="hive.dw.dm_orders_d",
        columns=["order_id"],
        grain_candidates=[["order_id"]],
        project_id="project-a",
    )
    second = PinnedTableProof(
        table_fqn="hive.dw.dm_returns_d",
        columns=["order_id"],
        grain_candidates=[["order_id"]],
        project_id="project-b",
    )
    pinned = PinnedZoneBCatalog.from_tables(
        [first, second], b_snapshot_ref=SNAPSHOT, project_id="project-a"
    )

    assert [table.table_fqn for table in pinned.tables] == ["hive.dw.dm_orders_d"]
    with pytest.raises((TypeError, ValidationError)):
        pinned.tables = ()
    with pytest.raises((TypeError, ValidationError)):
        first.columns = ()


def test_source_aliases_resolve_to_one_physical_table_and_grain_is_logical():
    aliased_catalog = catalog(
        tables=[
            PinnedTableProof(
                table_fqn="cat.dw.dm_orders_d",
                columns=["order_id", "net_profit_amt"],
                grain_candidates=[["order_id"]],
            )
        ]
    )
    result = prove_sql_variant(
        evidence(
            source_table="dw.dm_orders_d",
            source_tables=["cat.dw.dm_orders_d"],
            logical_field_map={"order_id": "order_key"},
        ),
        aliased_catalog,
    )

    assert result.is_admitted
    assert result.admitted.logical_fields["order_id"] == "order_key"
    assert result.admitted.grain_columns == ["order_key"]


def test_logical_field_map_collision_is_blocked():
    result = prove_sql_variant(
        evidence(logical_field_map={"order_id": "key", "buyer_group": "key"}),
        catalog(),
    )

    assert codes(result) == ["LOGICAL_FIELD_COLLISION"]


def test_physical_aliases_cannot_choose_a_logical_field_by_insertion_order():
    source = evidence()
    pinned = catalog()
    for alias in ("NET_PROFIT_AMT", f"{TABLE}.net_profit_amt"):
        for other in ("profit", "other"):
            entries = [("net_profit_amt", "profit"), (alias, other)]
            for order in (entries, entries[::-1]):
                source.logical_field_map = dict(order)
                proof = prove_sql_variant(source, pinned)
                if other == "profit":
                    assert proof.is_admitted and proof.admitted.logical_formula == "SUM(profit)"
                else:
                    assert codes(proof) == ["LOGICAL_FIELD_COLLISION"]
                    assert proof.outcome.value == "unsafe_or_ambiguous"
                    with pytest.raises(ValueError):
                        rewrite_physical_to_logical(source.formula, TABLE, source.logical_field_map)


def test_implicit_and_explicit_logical_field_collisions_are_blocked():
    result = prove_sql_variant(
        evidence(logical_field_map={"net_profit_amt": "order_id"}),
        catalog(),
    )

    assert codes(result) == ["LOGICAL_FIELD_COLLISION"]


def test_pre_pinned_proof_without_project_inherits_catalog_project():
    pre_pinned = PinnedTableProof(
        table_fqn="hive.dw.dm_orders_d",
        columns=["order_id", "net_profit_amt"],
        grain_candidates=[["order_id"]],
        snapshot_ref=SNAPSHOT,
    )
    pinned = PinnedZoneBCatalog.from_tables(
        [pre_pinned], b_snapshot_ref=SNAPSHOT, project_id="project-a"
    )

    assert pinned.project_id == "project-a"
    assert pinned.tables[0].project_id == "project-a"


def test_metric_ref_avoids_underscore_truncation_and_literal_space_collisions():
    single = stable_variant_metric_ref("sales", "net_profit")
    double = stable_variant_metric_ref("sales", "net__profit")
    long_a = stable_variant_metric_ref("sales", "a" * 120 + "甲")
    long_b = stable_variant_metric_ref("sales", "a" * 120 + "乙")
    space_one = stable_variant_metric_ref("sales", "net_profit", ["buyer_group = 'A B'"])
    space_two = stable_variant_metric_ref("sales", "net_profit", ["buyer_group = 'A  B'"])

    assert single != double
    assert long_a != long_b
    assert space_one != space_two
    for ref in (single, double, long_a, long_b, space_one, space_two):
        assert re.fullmatch(r"metric:[a-z][a-z0-9_]*__[a-z][a-z0-9_]*", ref)
        assert ref.count("__") == 1
        assert len(ref) <= 160


def test_unicode_metric_names_have_distinct_digest_refs():
    sales = stable_variant_metric_ref("销售域", "净利润")
    revenue = stable_variant_metric_ref("销售域", "收入")

    assert sales != revenue
    assert re.fullmatch(r"metric:[a-z][a-z0-9_]*__[a-z][a-z0-9_]*", sales)
    assert re.fullmatch(r"metric:[a-z][a-z0-9_]*__[a-z][a-z0-9_]*", revenue)
    assert len(sales) <= 160 and len(revenue) <= 160


def test_metric_ref_uses_rewritten_filters_for_qualifier_invariance():
    qualified = prove_sql_variant(
        evidence(required_filters=["dw.dm_orders_d.buyer_group = 'A'"]), catalog()
    )
    unqualified = prove_sql_variant(evidence(required_filters=["buyer_group = 'A'"]), catalog())

    assert qualified.is_admitted and unqualified.is_admitted
    assert qualified.admitted.required_filters == unqualified.admitted.required_filters
    assert qualified.admitted.metric_ref == unqualified.admitted.metric_ref


def test_safe_filter_boolean_comparisons_are_admitted():
    result = prove_sql_variant(
        evidence(
            required_filters=[
                "buyer_group NOT IN ('A', 'B')",
                "biz_date IS NOT NULL",
                "NOT (order_id >= 1 OR order_id <> 3)",
            ]
        ),
        catalog(),
    )

    assert result.is_admitted


@pytest.mark.parametrize(
    "predicate",
    [
        "buyer_group = 'Ａ'",
        "buyer_group = 'A'\u00a0",
        "buyer_group\u200b = 'A'",
        "buyer_group = 'A\u034fB'",
        "buyer_group = 'A\ufe0fB'",
        "buyer_group = 'A\u2028B'",
        "buyer_group = '' OR buyer_group = 'A\\%B'",
        "buyer_group = 'A' # comment",
        "buyer_group = order_id",
        "\"buyer_group\" = 'A'",
        "`buyer_group` = 'A'",
        "LOWER(buyer_group) = 'a'",
        "buyer_group BETWEEN 1 AND 2",
        "ROW_NUMBER() OVER (ORDER BY order_id) = 1",
    ],
)
def test_unsafe_filter_text_and_expressions_are_rejected(predicate):
    result = prove_sql_variant(evidence(required_filters=[predicate]), catalog())

    assert not result.is_admitted
    assert any(blocker.code == "FILTER_REJECTED" for blocker in result.blockers)


@pytest.mark.parametrize(
    "expression",
    [
        "SUM(net_profit_amt); DROP TABLE dw.dm_orders_d",
        "SUM(net_profit_amt) -- comment",
        'SUM("net_profit_amt")',
        "SUM(`net_profit_amt`)",
        "SUM(net_profit_amt\\'x)",
        "a; = SUM(net_profit_amt)",
        "a /*comment*/ = SUM(net_profit_amt)",
        "a #comment = SUM(net_profit_amt)",
        '"a" = SUM(net_profit_amt)',
        "SUM(net_profit_amt)\u00a0",
        "\x0bSUM(net_profit_amt)",
        "SUM(CASE WHEN buyer_group = 'A\u034fB' THEN net_profit_amt ELSE 0 END)",
        "SUM(CASE WHEN buyer_group = 'A\ufe0fB' THEN net_profit_amt ELSE 0 END)",
    ],
)
def test_unsafe_formula_text_is_rejected_by_rewrite(expression):
    with pytest.raises(ValueError):
        rewrite_physical_to_logical(expression)
    result = prove_sql_variant(evidence(expression), catalog())
    assert not result.is_admitted
    assert result.blockers[0].code == "FORMULA_REJECTED"


def test_from_session_reads_without_autoflush_and_keeps_database_unchanged():
    with _committed(
        _config("project-a"),
        _batch(SNAPSHOT, "project-a"),
        _table("included", "project-a", SNAPSHOT, "hive.dw.dm_orders_d"),
    ) as db:
        tracked = db.get(ZoneBTableSnapshot, "included")
        tracked.table_name = "changed-but-uncommitted"
        assert tracked in db.dirty
        PinnedZoneBCatalog.from_session(db, "project-a", SNAPSHOT)
        assert tracked in db.dirty
        with Session(db.get_bind()) as verifier:
            assert verifier.get(ZoneBTableSnapshot, "included").table_name == "dm_orders_d"


def test_current_batch_pointer_overrides_import_time():
    config = _config("project-a")
    config.current_batch_id = SNAPSHOT
    with _committed(
        config,
        _batch(SNAPSHOT, "project-a", created_at=datetime(2023, 1, 1, tzinfo=UTC)),
        _batch("newer", "project-a", created_at=datetime(2024, 1, 1, tzinfo=UTC)),
        _table("included", "project-a", SNAPSHOT, "hive.dw.dm_orders_d"),
    ) as db:
        assert PinnedZoneBCatalog.from_session(db, "project-a", SNAPSHOT).tables
        with pytest.raises(ValueError, match="stale"):
            PinnedZoneBCatalog.from_session(db, "project-a", "newer")


def test_from_session_rejects_historical_imported_batch_when_newer_batch_exists():
    older = datetime(2025, 1, 1, tzinfo=UTC)
    with _committed(
        _config("project-a"),
        _batch("old-snapshot", "project-a", created_at=older),
        _batch("new-snapshot", "project-a", created_at=older + timedelta(days=1)),
        _table("old-table", "project-a", "old-snapshot", "hive.dw.dm_orders_d"),
    ) as db:
        with pytest.raises(ValueError, match="stale"):
            PinnedZoneBCatalog.from_session(db, "project-a", "old-snapshot")


def test_from_session_rejects_snapshot_that_differs_from_published_build():
    with _committed(
        _config("project-a"),
        _batch(SNAPSHOT, "project-a"),
        _table("included", "project-a", SNAPSHOT, "hive.dw.dm_orders_d"),
        _build("project-a", "other-snapshot"),
        CurrentRelease(project_id="project-a", release_id="release-1"),
    ) as db:
        with pytest.raises(ValueError, match="stale"):
            PinnedZoneBCatalog.from_session(db, "project-a", SNAPSHOT)


@pytest.mark.parametrize(
    ("baseline_pending", "scope_hash", "approved_scope_hash"),
    [(True, "scope", "scope"), (False, "other", "other"), (False, "scope", "other")],
)
def test_from_session_rejects_pending_or_mismatched_dtb_baseline(
    baseline_pending, scope_hash, approved_scope_hash
):
    with _committed(
        _batch(SNAPSHOT, "project-a"),
        _table("included", "project-a", SNAPSHOT, "hive.dw.dm_orders_d"),
        _config(
            "project-a",
            baseline_pending=baseline_pending,
            scope_hash=scope_hash,
            approved_scope_hash=approved_scope_hash,
        ),
    ) as db:
        with pytest.raises(ValueError, match="baseline"):
            PinnedZoneBCatalog.from_session(db, "project-a", SNAPSHOT)


@pytest.mark.parametrize(
    ("persisted", "mutate", "match"),
    [
        (
            {"build_b_version": "other-snapshot"},
            ("build", "b_version", SNAPSHOT),
            "stale",
        ),
        (
            {"baseline_pending": True},
            ("config", "baseline_pending", False),
            "baseline",
        ),
        (
            {"config_scope_hash": "other"},
            ("config", "scope_hash", "scope"),
            "baseline",
        ),
        (
            {"approved_scope_hash": "other"},
            ("config", "approved_scope_hash", "scope"),
            "baseline",
        ),
        (
            {"batch_scope_hash": "other"},
            ("batch", "scope_hash", "scope"),
            "baseline",
        ),
    ],
)
def test_from_session_ignores_unflushed_orm_identity_map_guard_bypass(persisted, mutate, match):
    with _committed(
        _batch(
            SNAPSHOT,
            "project-a",
            scope_hash=persisted.get("batch_scope_hash", "scope"),
        ),
        _table("included", "project-a", SNAPSHOT, "hive.dw.dm_orders_d"),
        _config(
            "project-a",
            baseline_pending=persisted.get("baseline_pending", False),
            scope_hash=persisted.get("config_scope_hash", "scope"),
            approved_scope_hash=persisted.get("approved_scope_hash", "scope"),
        ),
        _build("project-a", persisted.get("build_b_version", SNAPSHOT)),
        CurrentRelease(project_id="project-a", release_id="release-1"),
    ) as db:
        subject, attr, new_value = mutate
        lookup = {
            "build": db.get(Build, "job-release-1"),
            "config": db.get(DtbPullConfig, "project-a"),
            "batch": db.get(DtbPullBatch, SNAPSHOT),
        }
        target_obj = lookup[subject]
        setattr(target_obj, attr, new_value)
        with pytest.raises(ValueError, match=match):
            PinnedZoneBCatalog.from_session(db, "project-a", SNAPSHOT)
        assert target_obj in db.dirty


def test_from_session_ignores_unflushed_orm_identity_map_column_mutations():
    with _committed(
        _batch(SNAPSHOT, "project-a"),
        _table("included", "project-a", SNAPSHOT, "hive.dw.dm_orders_d"),
        _config("project-a", baseline_pending=False),
        _build("project-a", SNAPSHOT),
        CurrentRelease(project_id="project-a", release_id="release-1"),
    ) as db:
        tbl = db.get(ZoneBTableSnapshot, "included")
        tbl.columns_json = json.dumps([{"column_name": "injected_col"}])
        pinned = PinnedZoneBCatalog.from_session(db, "project-a", SNAPSHOT)
        assert pinned.tables[0].columns == ("order_id", "net_profit_amt")
        assert tbl in db.dirty
