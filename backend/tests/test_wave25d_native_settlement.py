"""Wave 25-D settlement against synthetic frozen sources and pinned columns."""

import pytest
from test_wave19g_native_projection import ROOT, SQL, TEST, build, claim
from test_wave22f_native_settlement import CATALOG, FIELD, TABLE, VALUE, assert_unsupported, settle
from test_wave24d_native_unlock import INVERSE, assert_emitted, dictionary, metadata_plan

from semantica_agent.modules.semantics.native import validate_tree

ROW = "| col_a | ✅ | GROUP BY | — |"
GROUP = "维度 col_a 可拆，来源为 GROUP BY；限制列为 —，未列出拆解限制。"
DEPENDENCY = "- 依赖字段: `col_a`"
NOTE = "CASE 条件未为真时，该记录对求和的贡献值为 0。"
ELSE = "CASE 条件未判定为真时，ELSE 0"
OMIT = f"{INVERSE} 的记录不按 col_b 计入"
EXPLICIT = OMIT + "，其贡献为 0。"


@pytest.mark.parametrize("grain", [True, False])
@pytest.mark.parametrize(
    "note",
    [
        NOTE,
        ELSE,
        OMIT,
        EXPLICIT,
        OMIT + ".",
        "CASE 条件不为真时，贡献为 0。",
        "CASE 条件为假或未知时，贡献值为 0。",
        "CASE 条件未判为真时，ELSE 0。",
    ],
)
def test_pinned_case_annotations(grain, note):
    plan = build(sql=SQL, conditions=[TEST], exceptions=[note], grain=grain)
    assert_emitted(plan, "metric" if grain else "pending_metrics", {"col_a", "col_b", "col_g"})
    assert plan.claims[0].statement.exceptions == [note] and note not in str(plan.docs)


@pytest.mark.parametrize("note", [NOTE, ELSE, EXPLICIT])
def test_exact_signed_fallback(note):
    plan = build(sql=SQL.replace("ELSE 0", "ELSE -1.5"), exceptions=[note.replace("0", "-1.5")])
    assert_emitted(plan, "pending_metrics", {"col_a", "col_b"})


@pytest.mark.parametrize("note", [NOTE, ELSE, OMIT, EXPLICIT])
@pytest.mark.parametrize(
    "old,new",
    [
        ("col_a", "col_z"),
        ("col_b", "col_z"),
        ("SUM", "AVG"),
        ("ELSE", "WHEN col_a = 'V3' THEN col_b ELSE"),
        ("ELSE 0", "ELSE 1"),
    ],
)
def test_case_requires_exact_pinned_single_sum(note, old, new):
    if old.startswith("col_"):
        note = note.replace(old, new)
    plan = build(sql=SQL.replace(old, new), exceptions=[note])
    assert not plan.docs and plan.claims[0].blocker_code == "PUBLIC_TEXT_UNSAFE"


@pytest.mark.parametrize(
    "note",
    [
        OMIT.replace(INVERSE, TEST),
        OMIT.replace("col_b", "col_g"),
        OMIT.replace("V1", "V3"),
        EXPLICIT.replace("0", "0.0"),
    ],
)
def test_inverse_must_match(note):
    assert not build(sql=SQL, exceptions=[note]).docs


@pytest.mark.parametrize("sql", ["AVG(col_b)", "SUM(col_z)"])
@pytest.mark.parametrize("field", ["conditions", "exceptions"])
@pytest.mark.parametrize("note", [NOTE, "甲的记录不按乙计入", "甲的记录不计入乙"])
def test_annotations_require_executable_case(sql, field, note):
    plan = build(sql=sql, **{field: [note]})
    assert not plan.docs and plan.claims[0].blocker_code == "PUBLIC_TEXT_UNSAFE"


def test_inverse_only_in_exceptions():
    assert not build(sql=SQL, conditions=[OMIT]).docs


def description(plan):
    assert not plan.review_blockers, plan.review_blockers
    assert plan.docs and not list(validate_tree(plan.docs, "warehouse"))
    peer = plan.claims[-1]
    assert peer.destination == "rule"
    return plan.assets[peer.ref].payload["description"]


@pytest.mark.parametrize("change", [("✅", "❌"), ("GROUP BY", "字段推断"), ("—", "仅限甲")])
def test_grouping_checks_outside_anchor(change):
    other = ROW.replace("col_a", "`ＣＯＬ_Ａ`").replace(*change)
    tail = "\n" + ROW.replace("col_a", "col_b") + "\n" + other
    assert_unsupported(build(extra=GROUP, raw=ROW, tail=tail))
    assert description(build(extra=GROUP, raw=ROW, tail="\n\n" + other)) == "可按属性甲分组。"


def test_grouping_checks_preceding_rows():
    def prepend(claims, lines):
        lines.insert(-1, ROW.replace("✅", "❌"))
        claims[-1] = claim("definition", GROUP, len(lines), raw=ROW, applicable_scope=ROOT)

    assert_unsupported(build(extra=GROUP, raw=ROW, alter=prepend))


@pytest.mark.parametrize("caption", [
    "依赖字段", "依赖列", "依赖字段名", "时间依赖字段", "Dependency Field", "dependency column",
    "Temporal Dependency Column", "时间依赖列名",
])
def test_dependency_alias_conflict_after_anchor(caption):
    assert_unsupported(build(extra="时间语义的" + DEPENDENCY[2:], raw="## 时间语义\n" + DEPENDENCY,
                             tail=f"\n- {caption}: `col_b`"))


def test_grouping_cells_allow_markdown_padding():
    assert description(build(extra=GROUP, raw="|`col_a`|✅|GROUP BY|—|")) == "可按属性甲分组。"


@pytest.mark.parametrize("source", ["GROUP BY", "字段推断"])
@pytest.mark.parametrize(
    "text",
    [
        GROUP,
        "维度可拆解性：col_a 可拆，来源为 GROUP BY，限制为 —。",
        "维度 col_a 可拆（✅），来源为 GROUP BY，限制栏为 —，未列出具体限制。原文：" + ROW,
    ],
)
def test_grouping_from_four_cells(text, source):
    plan = build(extra=text.replace("GROUP BY", source), raw=ROW.replace("GROUP BY", source))
    assert description(plan) == "可按属性甲分组。"
    assert "col_a" not in str(plan.docs)


@pytest.mark.parametrize(
    "raw",
    [
        ROW.replace("✅", "❌"),
        ROW.replace("col_a", "col_b"),
        ROW.replace("—", "仅限甲"),
        ROW.replace("GROUP BY", "字段推断"),
        ROW.replace(" — |", ""),
        GROUP,
        ROW + "\n" + ROW.replace("✅", "❌"),
    ],
)
def test_group_needs_full_row(raw):
    assert_unsupported(build(extra=GROUP, raw=raw))


@pytest.mark.parametrize(
    "text",
    [
        GROUP.replace("可拆", "不可拆"),
        GROUP.replace("—", "仅限甲"),
        GROUP + "原文：" + ROW.replace("✅", "❌"),
    ],
)
def test_group_cannot_contradict_frozen_row(text):
    assert_unsupported(build(extra=text, raw=ROW))


@pytest.mark.parametrize("prefix", ["时间语义的", "时间语义："])
@pytest.mark.parametrize("heading", ["## 时间语义", "时间语义"])
def test_temporal_heading(prefix, heading):
    plan = build(extra=prefix + DEPENDENCY[2:], raw=heading + "\n" + DEPENDENCY)
    assert plan.docs and plan.claims[0].ref == plan.claims[-1].ref
    assert "col_a" not in str(plan.docs)


@pytest.mark.parametrize(
    "raw",
    [
        DEPENDENCY,
        "## 时间语义",
        "## 甲项\n" + DEPENDENCY,
        "## 时间语义\n" + DEPENDENCY[2:],
        "## 时间语义\n" + DEPENDENCY.replace("col_a", "col_b"),
        "## 时间语义\n" + DEPENDENCY + "\n- 依赖字段: `col_b`",
    ],
)
def test_unique_temporal_proof(raw):
    assert_unsupported(build(extra="时间语义的" + DEPENDENCY[2:], raw=raw))


@pytest.mark.parametrize(
    "category,detail,expected",
    [
        ("度量-甲/乙", "项甲、丙/丁/戊数、项乙", "度量-甲、乙：项甲、丙、丁、戊数、项乙"),
        ("度量-甲/乙额", "侧甲拆分及AB", "度量-甲、乙额：侧甲拆分及AB"),
        ("维度-项甲/AB", "标签甲", "维度-项甲、AB：标签甲"),
        ("度量-项甲", "丙/丁/戊数", "度量-项甲：丙、丁、戊数"),
        ("度量-项数/项乙", "标签甲", "度量-项数/项乙：标签甲"),
        ("度量-项甲/项乙额", "标签甲", "度量-项甲、项乙额：标签甲"),
        ("维度-项甲/项乙", "标签甲", "维度-项甲、项乙：标签甲"),
        ("度量-项甲", "丙/丁/戊/己/庚/辛/壬数", "度量-项甲：丙、丁、戊、己、庚、辛、壬数"),
    ],
)
def test_verified_taxonomy(category, detail, expected):
    plan = dictionary(detail, category=category)
    payload = assert_emitted(plan, "rule", {FIELD, VALUE, *TABLE.split(".")})
    assert payload["description"] == expected


@pytest.mark.parametrize(
    "part",
    [
        "甲额/乙数",
        "甲值/乙量",
        "甲项/乙项之商",
        "甲/乙占比",
        "甲除以乙/丙",
        "甲/乙ＳＵＭ",
        "甲/乙ＩＤ",
    ],
)
def test_unsafe_slash_in_either_cell(part):
    assert_unsupported(dictionary(part, restricted={"id"}))
    assert_unsupported(dictionary("标签甲", category="度量-" + part, restricted={"id"}))


@pytest.mark.parametrize("pair", [
    "甲丙丁/乙戊己", "项甲丙丁/项乙戊己", "甲丙丁/甲戊己", "甲丙丁/乙戊己AB",
    "甲额/乙数", "甲值/乙量", "甲比/乙项", "甲项/乙率",
])
def test_category_requires_concise_list(pair):
    assert_unsupported(dictionary("标签甲", category="度量-" + pair))


@pytest.mark.parametrize("word", ["之商", "之比", "除以", "相除", "比值", "比率", "占比"])
def test_arithmetic_without_slash(word):
    assert_unsupported(dictionary("甲与乙" + word))
    assert_unsupported(dictionary("标签甲", category="度量-甲与乙" + word))


@pytest.mark.parametrize("token", ["ＩＤ", "ｉｄ", "ｓｕｍ", "ＳＵＭ", "sum", "SuM", "ＡＢ"])
def test_catalog_requires_ascii_uppercase(token):
    assert_unsupported(dictionary("标签" + token))
    assert_unsupported(dictionary("标签甲", category="维度-甲" + token))


def test_full_width_abbreviations_without_slashes():
    table, = CATALOG.tables
    other = table.model_copy(update={"table_fqn": "cat.db_a.tbl_a", "columns": ("id",)})
    catalog = CATALOG.model_copy(update={"tables": (table, other)})
    for token in ("ＳＵＭ", "ＩＤ"):
        assert_unsupported(dictionary("标签" + token, catalog=catalog))
        assert_unsupported(dictionary("标签甲", category="维度-甲" + token, catalog=catalog))


def test_metadata_preserves_outer_negation_and_key_identity():
    front = "---\na:\n  b: []\n  c: []\n---"
    assert_unsupported(metadata_plan(front=front, text="读取 `a.b`。", prefix="禁止"))
    assert_unsupported(metadata_plan(front=front, text="读取 `a.b`。", suffix="；读取 `a.c`。"))
    assert_unsupported(metadata_plan(text="读取 `relations.requires`。", prefix="禁止\n"))
    assert_unsupported(metadata_plan(condition=True, prefix="禁止"))
    assert_unsupported(metadata_plan(front=front, text="读取 `a.b` 后读取 `a.c`。"))


PROSE = "字段 `col_a` 变动时需重新验证。"


@pytest.mark.parametrize("kind", ["definition", "exception", "boundary"])
def test_pinned_prose_preserves_rule(kind):
    plan = build(extra=PROSE, kind=kind)
    if kind == "definition":
        assert description(plan) == "字段 属性甲 变动时需重新验证。"
    else:
        assert_emitted(plan, "pending_metrics", {"col_a", "col_b"})
        assert plan.claims[-1].ref == plan.claims[0].ref
        assert "字段 属性甲 变动时需重新验证" in str(plan.docs)
    assert "col_a" not in str(plan.docs) and plan.claims[-1].statement.assertion == PROSE


def test_standalone_prose_only_when_catalog_column_is_unique():
    text = f"使用表中物理字段 `{FIELD}`，不要自行创造同义字段。"
    peer = claim("definition", text, 1)
    plan = settle([text], [peer])
    assert description(plan) == "使用表中物理字段 属性甲，不要自行创造同义字段。"
    table, = CATALOG.tables
    other = table.model_copy(update={"table_fqn": "cat.db_a.tbl_a"})
    ambiguous = CATALOG.model_copy(update={"tables": (table, other)})
    for catalog in (None, ambiguous):
        assert_unsupported(settle([text], [claim("definition", text, 1)], catalog=catalog))


def test_prose_requires_frozen_clauses_and_clearance():
    assert_unsupported(build(extra=PROSE, raw="禁止" + PROSE))
    assert_unsupported(build(extra=PROSE, dropped=[4]))
    assert_unsupported(build(extra=PROSE, annotations=["字段 col_b 需验证。"]))
    plan = build(extra=PROSE, exceptions=["字段 col_b 需验证。"])
    assert not plan.docs and plan.claims[-1].blocker_code == "DEPENDENCY_BLOCKED"
    assert {blocker["code"] for blocker in plan.review_blockers} == {"PUBLIC_TEXT_UNSAFE"}


def test_bare_and_quoted_columns_in_conditions():
    condition = "使用表中物理字段 col_b，不要自行创造同义字段。"
    plan = build(extra=PROSE, annotations=[condition], raw=PROSE + "；" + condition)
    assert description(plan) == "字段 属性甲 变动时需重新验证。"
    assert plan.assets[plan.claims[-1].ref].payload["conditions"] == [
        "使用表中物理字段 属性乙，不要自行创造同义字段。"
    ]


@pytest.mark.parametrize("labels", [
    ("", "属性乙"), ("属性甲", "属性甲"), ("col_b", "属性乙"),
    ("属性Ａ", "属性A"), ("属性A", "属性a"), ("属性  A", "属性 a"),
])
def test_pinned_label_required(labels):
    for text, raw in [(PROSE, PROSE), (GROUP, ROW)]:
        assert_unsupported(build(extra=text, raw=raw, labels=labels))


@pytest.mark.parametrize(
    "operand",
    [
        "`col_z`",
        "`col_a` + col_b",
        "col_a = 1",
        "SUM(col_a)",
        "tbl_a.col_a",
        "col_a DIV 2",
        "col_a、col_g",
        "col_a、col_z",
    ],
)
def test_no_expression_or_partial_projection(operand):
    assert_unsupported(build(extra=PROSE.replace("`col_a`", operand)))


def test_prose_own_exception_cannot_disclose_column():
    text = f"字段 `{FIELD}` 变动时需重新验证。"
    exception = f"字段 {VALUE} 需验证。"
    raw = text + "；" + exception
    peer = claim("definition", text, 1, raw=raw, exceptions=[exception])
    assert_unsupported(settle([raw], [peer]))


def test_bare_columns_require_verified_projection():
    text = f"字段 {FIELD} 变动时需重新验证。"
    table, = CATALOG.tables
    other = table.model_copy(update={"table_fqn": "cat.db_a.tbl_a"})
    ambiguous = CATALOG.model_copy(update={"tables": (table, other)})
    assert_unsupported(settle([text], [claim("definition", text, 1)], catalog=ambiguous))
    assert_unsupported(build(extra=PROSE.replace("`col_a`", "`zzq`")))
    assert_unsupported(build(extra=PROSE.replace("`col_a`", "col_a"), labels=("", "属性乙")))


@pytest.mark.parametrize("text", [
    "计算公式为 col_a 除以 col_b。", "字段 col_a ＡＮＤ col_b 变动时需重新验证。",
    "字段 col_a ＯＲ col_b 变动时需重新验证。", "字段 col_a 乘以 col_b。",
    *(f"字段 col_a 取值为{left}col_b{right}时需重新验证。" for left, right in
      ("“”", "‘’", "\"\"", "''", "「」", "『』")),
])
def test_column_prose_rejects_expressions_and_literals(text):
    assert_unsupported(build(extra=text))


@pytest.mark.parametrize("kind", ["definition", "boundary", "exception"])
def test_unpinned_bare_column_cannot_fall_through(kind):
    assert_unsupported(build(extra=PROSE.replace("`col_a`", "col_z"), kind=kind))


def test_metadata_paths_with_underscores_are_not_columns():
    plan = metadata_plan(front="---\na_b:\n  c_d: []\n---", text="读取 `a_b.c_d`。")
    assert description(plan) == "读取 前文元数据项。"


def test_prose_cannot_drop_restrictions():
    assert_unsupported(build(extra=PROSE, raw=PROSE + "；仅适用于甲"))


@pytest.mark.parametrize("kind", ["definition", "boundary", "exception"])
def test_bare_single_word_physical_column_cannot_fall_through(kind):
    text = "使用表中物理字段 status，不要自行创造同义字段。"
    assert_unsupported(build(extra=text, kind=kind))


@pytest.mark.parametrize("other", ["- dependency field: `col_b`", "- 依赖列: `col_b`"])
def test_multiline_temporal_dependency_rejects_section_conflict(other):
    raw = "## 时间语义\n" + DEPENDENCY
    assert_unsupported(build(extra=raw, raw=raw, tail="\n" + other))
