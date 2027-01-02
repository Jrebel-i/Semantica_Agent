"""Wave 24-D native settlement from synthetic frozen evidence."""

import pytest
from test_wave19g_native_projection import PAIR, SQL, TEST, build, claim
from test_wave22f_native_settlement import (
    CATALOG,
    FIELD,
    HIDDEN,
    TABLE,
    VALUE,
    assert_unsupported,
    settle,
)
from test_wave23d_native_unlock import GENERATED, catalog_plan

from semantica_agent.modules.distillation.native_plan import NativePlan
from semantica_agent.modules.distillation.public_projection import exposes_identifier
from semantica_agent.modules.semantics.native import validate_tree

ELSE = "WHEN 条件不为真时，ELSE 0"
ROW = "WHEN 条件为假或未知时，该记录对求和的贡献值为 0。"
NAMED = "col_a 的 IN 判断未返回 TRUE（包括 FALSE 和 NULL）时，该行的求和项为 0。"
INVERSE = TEST.replace(" IN", " NOT IN")
EXCLUSION = f"{INVERSE} 的记录不计入 col_b，其贡献值为 0。"


def assert_emitted(plan, destination, restricted):
    peer = plan.claims[0]
    assert not plan.review_blockers, plan.review_blockers
    assert peer.destination == destination and peer.ref in plan.assets
    assert plan.docs and not list(validate_tree(plan.docs, "warehouse"))
    for path, doc in plan.docs.items():
        assert not exposes_identifier(doc, restricted), path
    return plan.assets[peer.ref].payload


@pytest.mark.parametrize("grain", [False, True])
@pytest.mark.parametrize("note", [ELSE, ROW, NAMED, EXCLUSION])
def test_case_annotations_stay_private(grain, note):
    conditions = [TEST, ELSE] if note == ELSE else [TEST]
    exceptions = [] if note == ELSE else [note]
    plan = build(sql=SQL, conditions=conditions, exceptions=exceptions, grain=grain)
    assert_emitted(plan, "metric" if grain else "pending_metrics", {"col_a", "col_b", "col_g"})
    peer = plan.claims[0]
    assert peer.statement.conditions == conditions and peer.statement.exceptions == exceptions
    assert note not in str(plan.docs)


@pytest.mark.parametrize("grain", [False, True])
@pytest.mark.parametrize("column", ["col_a", "col_b"])
@pytest.mark.parametrize("note", [ELSE, ROW, NAMED, EXCLUSION])
def test_new_case_annotations_require_both_pinned_columns(grain, column, note):
    sql = SQL.replace(column, "col_z")
    conditions = [TEST.replace(column, "col_z")]
    exceptions = []
    (conditions if note == ELSE else exceptions).append(note.replace(column, "col_z"))
    plan = build(sql=sql, conditions=conditions, exceptions=exceptions, grain=grain)
    assert not plan.docs and not plan.claims[0].ref
    assert plan.claims[0].blocker_code == "PUBLIC_TEXT_UNSAFE"


@pytest.mark.parametrize("note", [ELSE, ROW, NAMED, EXCLUSION])
def test_single_branch_annotation_cannot_cover_multiple_branches(note):
    sql = SQL.replace("ELSE", "WHEN col_a = 'V3' THEN col_b ELSE")
    plan = build(sql=sql, conditions=[TEST], exceptions=[note])
    assert not plan.docs and plan.claims[0].blocker_code == "PUBLIC_TEXT_UNSAFE"


@pytest.mark.parametrize("sql,note", [
    *((SQL, note.replace("0", "1")) for note in (ELSE, ROW, NAMED, EXCLUSION)),
    *((SQL.replace("SUM", "AVG"), note) for note in (ELSE, ROW, NAMED, EXCLUSION)),
    (SQL, EXCLUSION.replace(INVERSE, TEST)), (SQL, EXCLUSION.replace("col_b", "col_g")),
    (SQL, NAMED.replace("col_a", "col_g")), (SQL.replace(TEST, INVERSE), NAMED),
    (SQL.replace("col_a", "col_z"), NAMED.replace("col_a", "col_z")),
    (SQL.replace("col_a", "col_z"), EXCLUSION.replace("col_a", "col_z")),
    (SQL.replace("col_b", "col_z"), EXCLUSION.replace("col_b", "col_z")),
])
def test_unproved_case_annotations_block(sql, note):
    plan = build(sql=sql, conditions=[sql.split("WHEN ")[1].split(" THEN")[0]], exceptions=[note])
    assert not plan.docs
    assert {b["code"] for b in plan.review_blockers} == {"PUBLIC_TEXT_UNSAFE"}


@pytest.mark.parametrize("note", [ROW, NAMED, EXCLUSION])
def test_signed_decimal_fallback_matches_exactly(note):
    sql = SQL.replace("ELSE 0", "ELSE -2.5")
    plan = build(sql=sql, conditions=[TEST, ELSE.replace("0", "-2.5")],
                 exceptions=[note.replace("0", "-2.5")])
    assert_emitted(plan, "pending_metrics", {"col_a", "col_b"})


def test_negated_predicate_requires_exact_positive_inverse():
    plan = build(sql=SQL.replace(TEST, INVERSE), conditions=[INVERSE],
                 exceptions=[EXCLUSION.replace(INVERSE, TEST)])
    assert_emitted(plan, "pending_metrics", {"col_a", "col_b"})


def dictionary(detail, *, left="", right="", changed=None, restricted=(), frozen_pipes=True,
               catalog=CATALOG, category="维度-甲项"):
    body = f"{category} | {FIELD}, {VALUE} | {detail}"
    raw = f"| {body} |" if frozen_pipes else body
    peer = claim("definition", left + (changed or body) + right, 5, raw=raw, applicable_scope=TABLE)
    lines = [f"# 表：{TABLE}", "## 字段清单", "| 分类 | 代表字段 | 说明 |", "|---|---|---|", raw]
    plan = NativePlan({}, [peer], True, zone_b_catalog=catalog, restricted_identifiers=restricted,
                      document_texts={PAIR: "\n".join(lines)})
    plan.build()
    return plan


@pytest.mark.parametrize("left,right", [("", ""), ("| ", ""), ("", " |"), ("| ", " |")])
@pytest.mark.parametrize("detail", ["甲项/乙项", "甲项/乙ID", "甲/乙项、丙项/丁项"])
def test_catalog_cells_match_without_outer_pipes(left, right, detail):
    plan = dictionary(detail, left=left, right=right)
    payload = assert_emitted(plan, "rule", {FIELD, VALUE, *TABLE.split(".")})
    assert payload["description"] == "维度-甲项：" + detail.replace("/", "、")


@pytest.mark.parametrize("left,right", [("|", ""), ("|   ", ""), ("", "|"), ("", "   |")])
def test_retained_pipe_preserves_adjacent_space(left, right):
    assert_unsupported(dictionary("甲项/乙项", left=left, right=right))


@pytest.mark.parametrize("token", ["SUM", "IN", "MAX", "ID"])
def test_catalog_checks_suffixes_even_in_plain_prose(token):
    table, = CATALOG.tables
    other = table.model_copy(update={"table_fqn": "cat.t_0.t_2", "columns": ("id",)})
    catalog = CATALOG.model_copy(update={"tables": (table, other)})
    assert_unsupported(dictionary(f"甲类/乙类、丙{token}", catalog=catalog))
    assert_unsupported(dictionary("甲类/乙类", category=f"维度-主体{token}", catalog=catalog))


@pytest.mark.parametrize("changed", [
    f"维度-乙项 | {FIELD}, {VALUE} | 甲项/乙项", f"维度-甲项 | {VALUE}, {FIELD} | 甲项/乙项",
    f"维度-甲项 | {FIELD}, {VALUE} | 甲项/丙项", f"维度-甲项 | {FIELD},{VALUE} | 甲项/乙项",
])
def test_changed_cell_never_matches(changed):
    assert_unsupported(dictionary("甲项/乙项", changed=changed))


@pytest.mark.parametrize("token", ["SUM", "IN", "MAX", "SELECT", "XXX", "abc", "A", "ABCDEFG"])
def test_abbreviation_requires_safe_non_column(token):
    assert_unsupported(dictionary(f"甲项/乙{token}"))


@pytest.mark.parametrize("pair", ["Y/N", "T/F"])
def test_flag_pairs_still_require_clearance(pair):
    assert_unsupported(dictionary(pair, restricted={pair[0].lower()}))


def test_safe_abbreviation_still_requires_clearance_and_a_complete_frozen_row():
    assert_unsupported(dictionary("甲项/乙ID", restricted={"id"}))
    assert_unsupported(dictionary("甲项/乙ID", frozen_pipes=False))


@pytest.mark.parametrize("category", ["类别-甲项", "分类-甲项", "度量-甲项", "属性-甲项"])
def test_ambiguous_pair_is_not_a_list(category):
    assert_unsupported(catalog_plan([(category, "甲项/乙项")]))


PATH = "relations.requires"
FRONT = "---\nrelations:\n  requires: [甲项, 乙项]\n---"
PROSE = f"计算前必须完整读取 `{PATH}` 中的两个指标。"


def metadata_plan(front=FRONT, text=PROSE, *, condition=False, restricted=(), raw=None,
                  prefix="", suffix="", **fields):
    lines = front.splitlines()
    excerpt = prefix + (f"甲项定义；{text}" if condition else text) + suffix
    peer = claim("definition", "甲项定义" if condition else text, len(lines) + 1,
                 conditions=[text] if condition else [], raw=raw or excerpt, **fields)
    plan = NativePlan({}, [peer], True, zone_b_catalog=CATALOG, restricted_identifiers=restricted,
                      document_texts={PAIR: "\n".join([*lines, excerpt])})
    plan.build()
    return plan


@pytest.mark.parametrize("condition", [True, False])
def test_frozen_metadata_path_preserves_obligation(condition):
    plan = metadata_plan(condition=condition)
    peer, = plan.claims
    payload = assert_emitted(plan, "rule", {PATH, FIELD, HIDDEN, *TABLE.split(".")})
    projected = payload["conditions"][0] if condition else payload["description"]
    assert projected == "计算前必须完整读取 前文元数据项 中的两个指标。"
    assert PATH not in str(plan.docs) and PATH in str(peer.statement)


@pytest.mark.parametrize("name", [HIDDEN, FIELD, *TABLE.split("."), "cat", "zzq"])
@pytest.mark.parametrize("field", ["assertion", "conditions", "exceptions", "applicable_scope"])
def test_metadata_checks_all_projected_fields(name, field):
    text = f"读取 `{PATH}` 的 {name}"
    options = {
        "assertion": dict(text=text), "conditions": dict(text=text, condition=True),
        "exceptions": dict(exceptions=[name]), "applicable_scope": dict(applicable_scope=name),
    }
    assert_unsupported(metadata_plan(restricted={"ZZQ"}, **options[field]))


@pytest.mark.parametrize("value", ['!!int ""', '!!timestamp bad', '!!bool bogus',
                                   '[]\n  requires: []', '[]\nrelations:\n  requires: []'])
def test_invalid_frontmatter_blocks_without_raising(value):
    assert_unsupported(metadata_plan(front=f"---\nrelations:\n  requires: {value}\n---"))


@pytest.mark.parametrize("options", [
    dict(prefix="甲项\n```sql\n", suffix="\n```"), dict(suffix="\n~~~\n乙项\n~~~"),
    *(
        dict(text=f"`{PATH}` {op}")
        for op in ("DIV 2", "MOD 2", "% 2", "AND TRUE", "OR FALSE", "XOR TRUE")
    ),
    dict(text=f"甲项按 `{PATH}` % 2 分组"),
    *(dict(text=f"{op} `{PATH}`") for op in ("NOT", "DISTINCT", "SELECT")),
    dict(front=""), dict(front="甲项\n" + FRONT), dict(front=FRONT[:-3]),
    dict(front=FRONT.replace("requires", "other")), dict(front=FRONT.replace("]", "")),
    dict(front="---\nrelations.requires: []\n---"), dict(front="---\nrelations: requires\n---"),
    dict(text=PROSE.replace("`", "")), dict(text=PROSE + " `other.key`"),
    dict(text=f"SUM(`{PATH}`)"), dict(text=f"SELECT `{PATH}` FROM tbl_a"),
    dict(text=f"甲项取 SUM(`{PATH}`)"), dict(text=f"甲项 SELECT `{PATH}`"),
    dict(front=FRONT + "\n```sql"), dict(text=PROSE.replace("` 中", "`.col_a 中")),
    dict(text=f"`{PATH}` = 1"), dict(raw="甲项"),
    *(dict(restricted=[name]) for name in (PATH.upper(), "relations", "requires")),
    *(dict(front=f"---\n{parent}:\n  {child}: []\n---",
           text=PROSE.replace(PATH, f"{parent}.{child}"))
      for parent, child in (TABLE.split("."), ("relations", FIELD), ("cat", "requires"))),
])
def test_unproved_or_physical_paths_block(options):
    assert_unsupported(metadata_plan(**options))


def test_different_version_cannot_supply_missing_frontmatter():
    peer = claim("definition", PROSE, 1)
    plan = NativePlan({}, [peer], True, zone_b_catalog=CATALOG,
                      document_texts={PAIR: PROSE, (PAIR[0], "v2"): FRONT + "\n" + PROSE})
    plan.build()
    assert_unsupported(plan)


@pytest.mark.parametrize("tag", ["LLM", "AI", "auto", "script", "bot", "v1", "v1.0", "v2.1.3",
                                 "v1.2.3.4", "v" + "1" * 23])
def test_verified_generator_tag_is_skipped(tag):
    raw = GENERATED.replace(".py -->", f".py ({tag}) -->")
    peer = claim("definition", raw, 2)
    plan = settle(["甲项定义", raw], [claim("definition", "甲项定义", 1), peer])
    assert_emitted(plan, "rule", {FIELD, VALUE, *TABLE.split(".")})
    assert peer.destination == "skip" and not peer.ref


@pytest.mark.parametrize("tag", ["仅限场景甲", "必须排除乙项", "ONLY", "v1 甲项", "v.", "v...",
                                 "v2..1", "v1.2.3.4.5", "v" + "1" * 24])
def test_header_cannot_discard_qualification(tag):
    raw = GENERATED.replace(".py -->", f".py ({tag}) -->")
    assert_unsupported(settle(["甲项定义", raw], [claim("definition", "甲项定义", 1),
                                            claim("definition", raw, 2)]))
