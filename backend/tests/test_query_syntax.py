"""Static SQL only. Synthetic catalog and no connection to any query engine."""

import pytest
from sqlglot import exp

from semantica_agent.modules.query.syntax import analyze, parse_readonly

FACT = "hive.air.sales"
DIM = "hive.air.carriers"
TABLES = {FACT: {"id", "amount", "dt"}, DIM: {"id", "name"}}
PARTITIONS = {FACT: {"dt"}}


def check(sql, dialect="Doris"):
    return analyze(parse_readonly(sql, dialect), TABLES, PARTITIONS)


@pytest.mark.parametrize("dialect", ["Doris", "Presto"])
def test_nested_cte_lineage_and_preaggregation(dialect):
    tree = parse_readonly(
        """
        WITH scoped AS (
            SELECT id AS k, amount FROM hive.air.sales WHERE dt BETWEEN '20261101' AND '20261130'
        ), summary AS (
            SELECT s.k, SUM(s.amount) AS total, COUNT(*) AS n FROM scoped s GROUP BY s.k
        )
        SELECT t.k, d.name, ROUND(t.total / NULLIF(t.n,0),2) AS mean
        FROM summary t JOIN (SELECT id, name FROM hive.air.carriers) d ON t.k = d.id
        ORDER BY mean DESC LIMIT 50;
    """,
        dialect,
    )
    result = analyze(tree, TABLES, PARTITIONS)
    assert result.tables == set(TABLES)
    assert not result.partition_errors
    assert result.pruned == ["dt BETWEEN '20261101' AND '20261130'"]
    origins = {c.sql(): result.columns.get(id(c)) for c in tree.find_all(exp.Column)}
    assert origins["t.k"] == origins["s.k"] == (FACT, "id")
    assert origins["d.name"] == (DIM, "name")
    assert origins["s.amount"] == (FACT, "amount")
    assert origins["t.total"] is None


@pytest.mark.parametrize(
    "sql",
    [
        "",
        "select id from hive.air.sales; delete from x",
        "select 1; select 2",
        "delete from hive.air.sales",
        "insert into a.b.c select id from hive.air.sales",
        "with recursive r as (select id from r) select id from r",
        "with x as (delete from a.b.c) select id from x",
        "select a into x from a.b.c",
        "select id from a.b.c for update",
        "select unknown_fn(id) from a.b.c",
        "select RAND() from a.b.c",
        "select id from a.b.c union select id from b.c.d",
        "select id from a.b.c tablesample system (10)",
        "select * from unnest(a) t",
        "select 1 from a.b.c cross join b.c.d",
        "select id from a.b.c limit id",
        "select id from a.b.c where (",
    ],
)
def test_readonly_syntax(sql):
    with pytest.raises(ValueError):
        parse_readonly(sql, "Presto")


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM hive.air.sales",
        "SELECT s.* FROM hive.air.sales s",
        "SELECT id FROM sales",
        "SELECT id FROM air.sales",
        "SELECT id FROM private.air.sales",
        "SELECT unknown FROM hive.air.sales",
        "SELECT t.id FROM hive.air.sales s",
        "SELECT id FROM hive.air.sales s JOIN hive.air.carriers d ON s.id=d.id",
        "SELECT s.id FROM hive.air.sales s JOIN hive.air.carriers s ON s.id=s.id",
        "SELECT s.id FROM hive.air.sales s JOIN hive.air.carriers d ON s.id=d.bad",
        "WITH x AS (SELECT missing FROM hive.air.sales) SELECT count(*) FROM x",
        "WITH x AS (SELECT id FROM hive.air.sales) SELECT x.amount FROM x",
        "WITH x AS (SELECT id FROM hive.air.carriers) SELECT id FROM private.air.x",
        "WITH x AS (SELECT id FROM x) SELECT id FROM x",
        "SELECT id FROM (SELECT id,amount AS id FROM hive.air.sales) t",
        "SELECT id FROM hive.air.sales WHERE id IN (SELECT id FROM hidden.air.sales)",
        "SELECT id FROM hive.air.sales WHERE EXISTS (SELECT id FROM hive.air.carriers WHERE bad=1)",
        "SELECT id FROM hive.air.sales ORDER BY unknown",
        "SELECT 1",
    ],
)
def test_catalog_and_scopes_fail_closed(sql):
    with pytest.raises(ValueError):
        check(sql)


@pytest.mark.parametrize(
    "predicate",
    [
        "dt = 20261101",
        "20261101 = dt",
        "dt IN ('a','b')",
        "(dt >= 1 AND dt < 5) AND amount > 0",
        "dt = 1 OR (dt=2 AND amount > 0)",
        "dt = DATE '2026-12-01'",
    ],
)
def test_pruning_positive(predicate):
    result = check("SELECT COUNT(DISTINCT id) FROM hive.air.sales WHERE " + predicate)
    assert result.pruned and not result.partition_errors


@pytest.mark.parametrize(
    "predicate",
    [
        "dt=dt",
        "dt=1 OR 1=1",
        "dt>=1 OR dt<4",
        "dt IS NOT NULL",
        "NOT(dt=1)",
        "dt IN (1,dt)",
        "amount=3 /* dt = 2 */",
        "dt = COALESCE(1,dt)",
        "dt BETWEEN dt AND dt",
        "dt + 0 = 5",
        "dt <> 0",
    ],
)
def test_pruning_requires_literal_and_all_branches(predicate):
    result = check("SELECT COUNT(*) FROM hive.air.sales WHERE " + predicate)
    assert result.partition_errors and not result.pruned


def test_doris_string_cast_round_trips_per_expression():
    sql = f"SELECT CAST(CAST(id AS string) AS /* type */ STRING), CAST(amount AS INT) FROM {FACT}"
    normalized = parse_readonly(sql, "Doris").sql(dialect="doris")
    assert normalized.count("AS STRING") == 2
    assert parse_readonly(normalized, "Doris").sql(dialect="doris") == normalized


@pytest.mark.parametrize(
    "expr",
    [
        "CAST(id AS TEXT)",
        "CAST(id AS STRING(4))",
        "CAST(id AS /* STRING */ TEXT)",
        "CAST('CAST(id AS STRING)' AS TEXT)",
        "CAST(id AS STRING), CAST(amount AS TEXT)",
        "CAST(CAST(id AS TEXT) AS STRING)",
        "CAST(CAST(id AS STRING) AS TEXT)",
        "CAST(id AS STR\u0131NG)",
        "CAST(id AS \u017fTRING)",
        "id::STRING",
    ],
)
def test_doris_string_requires_exact_cast_token(expr):
    with pytest.raises(ValueError):
        parse_readonly(f"SELECT {expr} FROM {FACT}", "Doris")


def test_malformed_unclosed_doris_string_cast_raises_value_error():
    with pytest.raises(ValueError):
        parse_readonly("SELECT CAST(id AS STRING", "Doris")


@pytest.mark.parametrize("dialect", ["Doris", "Presto"])
@pytest.mark.parametrize(
    "expr",
    [
        "CAST('2026-06-01' AS DATE())",
        "CAST('2026-06-01' AS DATE(2))",
        "CAST('2026-06-01' AS DATE COLLATE)",
        "CAST('2026-06-01' AS DATE COLLATE day_num)",
        "CAST('2026-06-01' AS DATE COLLATE 'x')",
        "CAST('2026-06-01' AS DATE DEFAULT)",
        "CAST('2026-06-01' AS DATE DEFAULT id)",
        "CAST('2026-06-01' A\u017f DATE)",
    ],
)
def test_date_cast_rejects_extra_type_or_cast_modifiers(dialect, expr):
    with pytest.raises(ValueError):
        parse_readonly(f"SELECT {expr} FROM {FACT} WHERE dt=1", dialect)


@pytest.mark.parametrize("dialect", ["Doris", "Presto"])
@pytest.mark.parametrize("col", ["default", "collate"])
def test_cast_source_columns_named_default_or_collate_remain_valid(dialect, col):
    assert parse_readonly(f"SELECT CAST(t.{col} AS INT) FROM {FACT} t WHERE t.dt=1", dialect)


@pytest.mark.parametrize("target", ["STRING", "TEXT"])
def test_presto_rejects_string_and_text(target):
    with pytest.raises(ValueError):
        parse_readonly(f"SELECT CAST(id AS {target}) FROM {FACT}", "Presto")


def test_partition_exemption_belongs_to_an_accepted_scan_and_original_term():
    from dataclasses import replace

    tree = parse_readonly(
        f"SELECT a.id FROM {FACT} a JOIN {FACT} b ON a.id=b.id WHERE a.dt=1 AND b.dt>=2",
        "Doris",
    )
    result = analyze(tree, TABLES, PARTITIONS)
    where = tree.args["where"].this
    assert result.is_pure_partition_term(tree, where.this)
    assert not result.is_pure_partition_term(tree, where.expression)
    assert not result.is_pure_partition_term(tree.copy(), where.this)
    assert not result.is_pure_partition_term(tree, where.this.copy())
    # Explicitly verify that witness.pure is enforced (not mere dict membership)
    # and independently re-parsed ASTs are rejected.
    reparsed = parse_readonly(
        f"SELECT a.id FROM {FACT} a JOIN {FACT} b ON a.id=b.id WHERE a.dt=1 AND b.dt>=2",
        "Doris",
    )
    assert not result.is_pure_partition_term(reparsed, reparsed.args["where"].this.this)
    key = (id(tree), id(where.this))
    result.partition_terms[key] = replace(result.partition_terms[key], pure=False)
    assert not result.is_pure_partition_term(tree, where.this)


def test_each_scan_requires_local_predicate():
    result = check("""SELECT a.id FROM hive.air.sales a INNER JOIN hive.air.sales b
           ON a.id=b.id AND b.dt=1 WHERE a.dt=1""")
    assert len(result.partition_errors) == 1 and len(result.pruned) == 1
    assert check(
        """WITH x AS (SELECT id,dt FROM hive.air.sales) SELECT id FROM x WHERE dt=1"""
    ).partition_errors
    assert check("""SELECT id FROM hive.air.sales WHERE id IN
                (SELECT id FROM hive.air.sales WHERE dt=1)""").partition_errors


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT a.id FROM hive.air.sales a JOIN hive.air.carriers c ON b.id=c.id "
        "JOIN hive.air.sales b ON a.id=b.id",
        "SELECT id FROM hive.air.sales WHERE id IN (SELECT id,name FROM hive.air.carriers)",
        "SELECT id FROM hive.air.sales WHERE EXISTS "
        "(SELECT x.id FROM hive.air.carriers d WHERE d.id=x.id)",
        "SELECT COUNT(*) FROM hive.air.sales GROUP BY 1",
        "SELECT id FROM hive.air.sales ORDER BY 4",
    ],
)
def test_unbound_join_or_implicit_columns(sql):
    with pytest.raises(ValueError):
        check(sql)


def test_pruning_details_omit_other_business_filters():
    result = check("SELECT amount FROM hive.air.sales WHERE dt >= 1 AND dt < 3 AND amount > 50")
    assert result.pruned == ["dt >= 1 AND dt < 3"]


def test_dialect_and_quoted_aliases():
    sql = 'SELECT "S"."id" AS "编号" FROM "hive"."air"."sales" "S" WHERE "S".dt=1'
    assert not check(sql, "Presto").partition_errors
    assert check("SELECT IFNULL(amount,0) FROM hive.air.sales WHERE dt=1").tables == {FACT}
    with pytest.raises(ValueError):
        check("SELECT IFNULL(amount,0) FROM hive.air.sales WHERE dt=1", "Presto")
    with pytest.raises(ValueError):
        parse_readonly("SELECT id FROM hive.air.sales", "postgres")


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT id, SUM(amount) FROM hive.air.sales WHERE dt=1",
        "SELECT id, SUM(amount) FROM hive.air.sales WHERE dt=1 GROUP BY dt",
        "SELECT amount + SUM(amount) FROM hive.air.sales WHERE dt=1",
        "SELECT id FROM hive.air.sales WHERE dt=1 GROUP BY id+1",
        "SELECT id FROM hive.air.sales WHERE dt=1 GROUP BY id, ROUND(SUM(amount),2)",
        "SELECT SUM(ROUND(MAX(amount),2)) FROM hive.air.sales WHERE dt=1",
        "SELECT COUNT(*) FROM hive.air.sales WHERE dt=1 AND SUM(amount)>0",
        "SELECT COUNT(*) FROM hive.air.sales s JOIN hive.air.carriers d ON MAX(s.id)=d.id",
        "SELECT id FROM hive.air.sales WHERE dt=1 GROUP BY id HAVING amount > 0",
        "SELECT SUM(amount) FROM hive.air.sales WHERE dt=1 ORDER BY id",
        "SELECT id FROM hive.air.sales WHERE dt=1 ORDER BY COUNT(*)",
        "SELECT a.id, COUNT(*) FROM hive.air.carriers a JOIN hive.air.carriers b "
        "ON a.id=b.id GROUP BY b.id",
        "WITH x AS (SELECT id, SUM(amount) AS s FROM hive.air.sales WHERE dt=1) SELECT s FROM x",
        "SELECT id FROM hive.air.carriers WHERE EXISTS "
        "(SELECT id, SUM(amount) FROM hive.air.sales WHERE dt=1)",
        "SELECT t.id, SUM(t.total) FROM (SELECT id, SUM(amount) AS total FROM hive.air.sales "
        "WHERE dt=1 GROUP BY id) t",
    ],
)
def test_aggregate_semantics_reject_invalid_scopes(sql):
    with pytest.raises(ValueError, match="聚合|分组"):
        check(sql)


@pytest.mark.parametrize("dialect", ["Doris", "Presto"])
@pytest.mark.parametrize(
    "sql",
    [
        "SELECT id, ROUND(SUM(amount),2) AS total FROM hive.air.sales s WHERE dt=1 "
        "GROUP BY s.id HAVING SUM(amount)>0 ORDER BY total",
        "SELECT s.id+1, SUM(amount)/NULLIF(COUNT(*),0) FROM hive.air.sales s WHERE dt=1 "
        "GROUP BY id ORDER BY s.id",
        "SELECT LOWER(name), COUNT(*) FROM hive.air.carriers GROUP BY LOWER(name)",
        "SELECT SUM(CASE WHEN amount>0 THEN amount ELSE 0 END) FROM hive.air.sales WHERE dt=1",
        "SELECT id FROM hive.air.sales WHERE dt=1 AND amount > "
        "(SELECT AVG(amount) FROM hive.air.sales WHERE dt=1)",
        "WITH x AS (SELECT id, SUM(amount) AS s FROM hive.air.sales WHERE dt=1 GROUP BY id) "
        "SELECT SUM(s) FROM x",
        "SELECT COUNT(*) FROM hive.air.carriers GROUP BY id ORDER BY id",
    ],
)
def test_aggregate_semantics_valid_queries(sql, dialect):
    assert not check(sql, dialect).partition_errors
