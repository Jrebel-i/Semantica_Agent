"""Local evidence proofs at the shared grounding and Stage 2 entry points."""

from dataclasses import replace

import pytest

from semantica_agent.semantic_audit.binding import SemanticClaimView as Claim
from semantica_agent.semantic_audit.binding import validate_semantic_binding
from semantica_agent.semantic_audit.contracts import ObligationItem
from semantica_agent.semantic_audit.grounding import plain_structured_defects, structured_defects
from semantica_agent.semantic_audit.wire import ResolvedEvidence


def bind(source, claim, literal, kind="CONDITION", owner="甲", polarity="REQUIRED", related=()):
    item = ObligationItem(
        id="o",
        source_span=source,
        kind=kind,
        polarity=polarity,
        value_or_operator=literal,
        applies_to=owner,
    )
    evidence = ResolvedEvidence("s", "", 1, 1, None, None, source)
    claims = claim if isinstance(claim, list) else [claim]
    return [
        d.code for d in validate_semantic_binding(item, claims, evidence, related_claims=related)
    ]


@pytest.mark.parametrize("compare", [plain_structured_defects, structured_defects])
@pytest.mark.parametrize("subset", [False, True])
def test_heading_ordinals_are_local(compare, subset):
    for body in ("说明③", "说明①，步骤③结束"):
        source = f"## 标题（{body}）"
        rendered = body.replace("①", "1").replace("③", "3")
        assert not compare(f"标题（{rendered}）", source, allow_subset=subset)
        for candidate in (f"标题（{rendered}）", f"标题：{rendered}"):
            assert not compare(source, candidate, allow_subset=subset)
            assert compare(source, candidate.replace("3", "4"), allow_subset=subset)
            assert compare(source, candidate.replace("标题", "选项"), allow_subset=subset)
    for arg in ("x③", "'③'", "`x③`", "说明²", "说明1③"):
        source = f"## 标题（{arg}）"
        altered = source.replace("③", "3").replace("²", "2")
        assert compare(source, altered, allow_subset=subset)
        assert compare(
            f"F({arg})", f"F({arg.replace('③', '3').replace('²', '2')})", allow_subset=subset
        )


def test_independent_sql_annotation():
    sql = "F(x) = 1"
    source = sql + " 说明(甲仅示例)"
    assert not structured_defects(source, sql)
    for bad in ("F(y) = 1", sql + " 说明(乙仅示例)", sql + " 甲仅示例"):
        assert structured_defects(source, bad)


def test_grounded_case_repetition():
    sql = "SUM(CASE WHEN x=1 THEN y ELSE 0 END)"
    note = "参与求和（ELSE 0）"
    assert not structured_defects(sql, sql + "\n" + note, allow_subset=True)
    assert not structured_defects(sql, sql + "\n每行以 0 " + note + "。", allow_subset=True)
    assert structured_defects(sql, sql + "\n参与求和（ELSE 1）")
    other = sql.replace("SUM", "AVG")
    assert structured_defects(other, other + "\n" + note, allow_subset=True)
    for bad in (
        "参与求和（ELSE 1）",
        "参与求和（ELSE '0'）",
        "F(ELSE 0)",
        "参与求和（0）",
        note + " G(x)",
    ):
        assert structured_defects(sql, sql + "\n" + bad, allow_subset=True)
    assert structured_defects(sql, sql.replace("THEN y", "THEN z") + "\n" + note, allow_subset=True)


@pytest.mark.parametrize("unit", ["(kg)", "（kg）"])
def test_adjacent_unit_notes(unit):
    source = f"甲项{unit}，乙项(L)精度2位小数"
    claim = Claim("definition", "甲项", target="甲项", unit="kg", scope="范围")
    assert not bind(source, claim, "kg", "UNIT", None)
    assert bind(source, replace(claim, unit="L"), "kg", "UNIT", None)
    assert bind(source, claim, "2位小数", "FACT", None)


def test_unstructured_condition_with_separate_exclusion():
    claim = Claim("definition", "alpha excluding beta")
    assert bind("alpha", claim, None) == ["CONDITION_OMISSION"]
    assert bind("alpha", Claim("definition", "not alpha"), None) == ["NEGATION_INVERSION"]
    assert bind("F(x)", claim, None, "FORMULA") == ["FORMULA_OR_UNIT_DRIFT"]


def test_default_requires_complete_positive_override():
    default = "“甲”默认指乙"
    override = "明确说“丙”时才查看丁"
    source = default + "；" + override + "。"
    claim = Claim("boundary", source, exceptions=(override,))
    for assertion in (source, default, "甲默认指乙"):
        assert not bind(source, replace(claim, assertion=assertion), default, "DEFINITION")
    for bad in (
        replace(claim, exceptions=()),
        replace(claim, exceptions=("查看丁",)),
        replace(claim, exceptions=(override.replace("丙", "戊"),)),
        replace(claim, exceptions=(override.replace("丁", "乙"),)),
        replace(claim, assertion=default.replace("指", "不指")),
        replace(claim, assertion=source + "不查看乙"),
        replace(claim, scope="不指乙"),
    ):
        assert bind(source, bad, default, "DEFINITION")
    assert bind(source, replace(claim, exceptions=()), override, "EXCEPTION", polarity="EXCLUDED")


def test_local_reference_and_destination_identity():
    link = "[甲项](./a.md)"
    source = f"见{link}。另见乙项。"

    def check(text, literal="甲项", span=source):
        return bind(span, Claim("reference", text), literal, "REFERENCE")

    assert not check("参见甲项文档")
    assert not check("乙项", "乙项")
    assert not check(link, link)
    assert not check("a.md")
    assert not check("参见甲项文档", span=source + "见[丙项](c.md)")
    for bad in (
        "见乙项",
        "甲项 b.md",
        "甲项 https://example.org/b",
        "[甲项](b.md)",
        "[甲项](./a.md) [乙项](b.md)",
        "甲项（b.md）",
        "不参考甲项",
        "甲项增加 2",
        "甲项变为丙项",
    ):
        assert check(bad)
    assert check("甲项", span=source + "见[甲项](b.md)")
    assert check("乙项", "乙项", source + "另见乙项。")
    assert check("甲项", "乙项")


def test_markdown_condition_compacts_only_masked_prose():
    source = "参见[甲项](./a.md)限定乙项，保留 'a b' 和 x >= 1"
    condition = "参见甲项限定乙项，保留 'a b' 和 x >= 1"
    claim = Claim("definition", source, (condition,))
    assert not bind(source, claim, "限定乙项", "FILTER")
    assert not bind(source, replace(claim, conditions=(source,)), "限定乙项", "FILTER")
    for bad in (
        condition.replace("a b", "ab"),
        condition.replace(">=", "<="),
        "不" + condition,
        condition.replace("和 x", "和x"),
    ):
        assert bind(source, replace(claim, conditions=(bad,)), "限定乙项", "FILTER")
    quoted = "保留 '甲[乙](p)丙' 限定乙项"
    altered = Claim("definition", quoted, ("保留 '甲乙丙' 限定乙项",))
    assert bind(quoted, altered, "限定乙项", "FILTER")
    assert bind(
        "a[b](p)限定乙项", Claim("definition", "乙项", ("ab限定乙项",)), "限定乙项", "FILTER"
    )


@pytest.mark.parametrize("dash", ["—", "-"])
def test_placeholder_has_no_implicit_semantics(dash):
    source = f"| 甲 | 乙 | 丙 |\n| --- | --- | --- |\n| x | y | {dash} |"
    claim = Claim("definition", source)

    def check(c):
        return bind(source, c, dash, "NEGATION", polarity="EXCLUDED")

    assert not check(claim)
    for bad in (
        source.replace("乙 | 丙", "丙 | 乙"),
        source.replace("x", "z"),
        source.replace(f"y | {dash}", f"{dash} | y"),
        source + "不限",
        "—",
    ):
        assert check(replace(claim, assertion=bad))
    assert check(replace(claim, exceptions=(dash,)))
    assert check(replace(claim, scope="不限"))


def test_suffixed_owner_requires_independent_unit():
    source = "甲项 U = x + y\n+ 按乙项分组"
    claim = Claim("formula", source, formula=source, object_name="甲项 U", target="甲项", unit="U")

    def check(c, span=source, related=()):
        return bind(span, c, "U", "UNIT", "甲项", related=related)

    assert not check(claim)
    for bad in (
        replace(claim, defaulted_fields=("unit",)),
        replace(claim, unit="V"),
        replace(claim, object_name="乙项 U"),
        replace(claim, object_name="甲项 UU"),
    ):
        assert check(bad)
    repeated = source + " U"
    assert not check(replace(claim, assertion=repeated, formula=repeated), repeated)
    for conflict in ("乙项 U", "甲项 V"):
        span = source + f"\n{conflict} = z"
        assert check(replace(claim, assertion=span, formula=span), span)
    assert check(claim, related=(replace(claim, unit="V"),))


def test_alignment_sequence_is_not_a_scalar():
    steps = "甲先分别聚合，再对齐周期、单位和支持的输出粒度后合并"
    prohibition = "禁止直接关联明细"
    source = steps + "；" + prohibition
    claim = Claim("boundary", source, (steps,), (prohibition,), target="甲")
    for kind, literal in (("UNIT", "单位"), ("SCOPE", "支持的输出粒度"), ("CONDITION", "分别聚合")):
        assert not bind(source, claim, literal, kind)
        for bad in (
            replace(claim, conditions=("对齐周期、单位和支持的输出粒度",)),
            replace(claim, conditions=(steps.replace("先", "后"),)),
            replace(claim, assertion=steps),
            replace(claim, unit="U"),
            replace(claim, grain="G"),
            replace(claim, target="乙"),
            replace(claim, exceptions=("允许直接关联明细",)),
        ):
            assert bind(source, bad, literal, kind)


def test_field_selection_is_not_a_unit():
    select, prohibition = "甲必须使用 `col_u`", "不得直接相加其他单位的值"
    source = select + "；" + prohibition
    claim = Claim("boundary", source, (select,), (prohibition,), target="甲")
    assert not bind(source, claim, "col_u", "UNIT")
    structured = replace(claim, conditions=(select, prohibition), exceptions=())
    assert not bind(source, structured, "col_u", "UNIT")
    assert not bind(source, replace(claim, conditions=("使用 `col_u`",)), "col_u", "UNIT")
    for bad in (
        replace(claim, unit="U"),
        replace(claim, unit="col_u"),
        replace(claim, conditions=()),
        replace(claim, conditions=("col_u",)),
        replace(claim, conditions=(select.replace("u", "v"),)),
        replace(claim, assertion=select),
        replace(claim, exceptions=("允许相加",)),
    ):
        assert bind(source, bad, "col_u", "UNIT")
    assert bind(source, claim, "U", "UNIT")


def test_ordered_definition_antecedent():
    source = "| 甲、乙、丙 | 使用丁 |"
    claim = Claim("definition", source, ("“甲”、“乙”或“丙”",))
    for kind in ("CONDITION", "CLASSIFICATION"):
        assert not bind(source, claim, "使用丁", kind)
        for bad in (
            "甲、乙",
            "甲、乙、丙、戊",
            "乙、甲、丙",
            "甲、乙和丙",
            "非甲、乙、丙",
            "甲、乙、乙",
        ):
            assert bind(source, replace(claim, conditions=(bad,)), "使用丁", kind)
        assert bind(source, replace(claim, assertion=source.replace("丁", "戊")), "使用丁", kind)


@pytest.mark.parametrize("kind", ["CONDITION", "FILTER"])
def test_second_cell_alternatives(kind):
    choice = "明确甲或乙"
    row = f"| 选项 | col_a / col_b，{choice} |"
    claim = Claim("filter", row, (choice,))
    assert not bind(row, claim, choice, kind)
    for bad in (
        replace(claim, conditions=()),
        replace(claim, conditions=("不" + choice,)),
        replace(claim, exceptions=(choice,)),
        replace(claim, assertion=row.replace("col_b", "col_c")),
        replace(claim, assertion=row.replace("/", "+")),
        replace(claim, scope="不" + choice),
    ):
        assert bind(row, bad, choice, kind)
    repeated = row.replace("选项", choice)
    assert bind(repeated, replace(claim, assertion=repeated), choice, kind)


def test_difference_is_not_eligibility():
    source = "甲与乙不同"

    def check(assertion, span=source):
        return bind(
            span, Claim("definition", assertion), "乙", "CLASSIFICATION", polarity="EXCLUDED"
        )

    assert not check(source)
    assert not check("甲与乙是不同的概念", "甲与乙是不同的概念")
    assert check("当甲与乙不同时排除乙", "当甲与乙不同时排除乙")
    for bad in ("甲与丙不同", "乙与甲不同", "甲与乙相同", "甲与乙不同，乙可用"):
        assert check(bad)
    assert check("甲不适用于乙", "甲不适用于乙")


@pytest.mark.parametrize("compare", [plain_structured_defects, structured_defects])
@pytest.mark.parametrize("subset", [False, True])
@pytest.mark.parametrize(
    ("source", "candidate"),
    [
        ("函数(变量③)", "函数(变量3)"),
        ("## 标题（说明③④）", "标题（说明34）"),
        ("F('③', G(x))", "F('3', G(x))"),
        ("F(G('③'), x)", "F(G('3'), x)"),
        *(("F(x) = 1 说明(值仅示例)", bad) for bad in ("F(x) + 1 = 1", "F(x)", "F(x) = 1 + x")),
    ],
)
def test_executable_tokens_survive_projection(compare, subset, source, candidate):
    errors = compare(source, candidate, allow_subset=subset)
    assert [e.code for e in errors] == ["FORMULA_OR_UNIT_DRIFT"]


def test_nested_literal_binding_preserves_raw_digits():
    source = "F('③', G(x))"
    altered = source.replace("③", "3")
    for formula in (altered, source):
        claim = Claim("formula", altered, formula=formula)
        assert bind(source, claim, None, "FORMULA") == ["FORMULA_OR_UNIT_DRIFT"]


@pytest.mark.parametrize("tail", [" * 0", " + z", "\n附加文字"])
def test_case_note_cannot_hide_assertion_drift(tail):
    sql = "SUM(CASE WHEN x=1 THEN y ELSE 0 END)"
    note = "参与求和（ELSE 0）"
    claim = Claim("formula", sql, (note,), formula=sql)
    assert not bind(sql, claim, None, "FORMULA")
    bad = replace(claim, assertion=sql + tail)
    assert bind(sql, bad, None, "FORMULA") == ["FORMULA_OR_UNIT_DRIFT"]
    for compare in (plain_structured_defects, structured_defects):
        for subset in (False, True):
            assert compare(sql, sql + tail + "\n" + note, allow_subset=subset)


def test_override_cannot_borrow_completeness_or_scope():
    default, override = "“甲”默认指乙", "明确说“丙”时才查看丁"
    source = default + "；" + override + "。"
    claim = Claim("boundary", default, exceptions=(override,))
    for scope in ("始终查看丁", "允许直接查看丁"):
        for bad in (replace(claim, scope=scope), replace(claim, conditions=(scope,))):
            assert bind(source, bad, default, "DEFINITION") == ["NEGATION_INVERSION"]
    incomplete = replace(claim, exceptions=())
    claims = [incomplete, replace(incomplete, assertion=source)]
    assert bind(source, claims, default, "DEFINITION") == ["EXCEPTION_OMISSION"]


@pytest.mark.parametrize(
    "texts",
    [
        ("[乙项](./a.md)",),
        ("[甲项](./a.md) b.md",),
        ("[甲项](./a.md) https://example.org/b",),
        ("乙项", "a.md"),
    ],
)
def test_reference_targets_must_agree_with_the_local_label(texts):
    source = "见[甲项](./a.md)。另见[乙项](./b.md)。"
    claims = [Claim("reference", text) for text in texts]
    assert bind(source, claims, "甲项", "REFERENCE") == ["MISSING_OBLIGATION"]


def test_condition_link_identity_precedes_projection():
    source = "参见[甲项](./a.md)限定乙项，保留 'a b' 和 x >= 1"
    for destination in ("other.md", "https://example.org/b"):
        claim = Claim("definition", source, (source.replace("./a.md", destination),))
        assert bind(source, claim, "限定乙项", "FILTER") == ["CONDITION_OMISSION"]
    ambiguous = source + "另见[甲项](./b.md)"
    claim = Claim("definition", ambiguous, (ambiguous,))
    assert bind(ambiguous, claim, "限定乙项", "FILTER") == ["CONDITION_OMISSION"]


def test_placeholder_eligibility_cannot_cross_rows():
    source = "| 甲 | 乙 | 丙 |\n| --- | --- | --- |\n| x | 仅甲 | — |\n| y | 不限 | z |"
    claim = Claim("definition", source, target="x")
    assert not bind(source, claim, "—", "NEGATION", "x", "EXCLUDED")
    for bad in (
        replace(claim, scope="不限"), replace(claim, target="y"), replace(claim, unit="U"),
        replace(claim, grain="G"), replace(claim, precision="2"),
    ):
        assert bind(source, bad, "—", "NEGATION", "x", "EXCLUDED") == ["EXCEPTION_OMISSION"]


def test_unit_requires_a_scalar_and_a_complete_formula():
    drift = ["FORMULA_OR_UNIT_DRIFT"]
    claim = Claim("definition", "函数", target="函数", unit="x + y")
    assert bind("函数(x + y)", claim, "x + y", "UNIT", None) == drift
    source = "甲项 U = x + y"
    formula = Claim("formula", source, formula="x", object_name="甲项 U", target="甲项", unit="U")
    assert bind(source, formula, "U", "UNIT", "甲项") == drift
    assert not bind(source, replace(formula, formula="x + y"), "U", "UNIT", "甲项")
    for conflict in ("乙项 U", "甲项 V"):
        span = source + f"\n+ {conflict} = z"
        bad = replace(formula, assertion=span, formula=span)
        assert bind(span, bad, "U", "UNIT", "甲项") == drift


def test_operation_requires_owner_and_structured_prohibition():
    steps = "先分别聚合甲，再对齐周期、单位和支持的输出粒度后合并"
    guard = "禁止直接关联明细"
    source = steps + "；" + guard
    claim = Claim("boundary", source, (steps,), (guard,), target="乙")
    for kind, literal in (("UNIT", "单位"), ("SCOPE", "支持的输出粒度")):
        assert bind(source, claim, literal, kind, "乙") == ["FORMULA_OR_UNIT_DRIFT"]
    select, guard = "甲必须使用 `col_u`", "不得直接相加其他单位的值"
    source = select + "；" + guard
    claim = Claim("boundary", source, (select,), (guard,), target="甲")
    for bad in (
        replace(claim, scope="允许混加其他单位"), replace(claim, scope="单位为U"),
        replace(claim, exceptions=()),
    ):
        assert bind(source, bad, "col_u", "UNIT") == ["FORMULA_OR_UNIT_DRIFT"]


@pytest.mark.parametrize("kind", ["CONDITION", "FILTER"])
def test_trailing_qualification_does_not_replace_first_trigger(kind):
    row = "| 当甲时 | col_a / col_b，当丙时使用丁 |"
    literal = "当丙时使用丁"
    claim = Claim("filter", row, (literal,))
    assert bind(row, claim, literal, kind) == ["CONDITION_OMISSION"]
    assert not bind(row, replace(claim, conditions=("当甲时", literal)), literal, kind)


@pytest.mark.parametrize(
    "source", ["甲不得与乙不同", "甲不适用于乙且甲与丙不同", "甲与丙且丁与乙不同"]
)
def test_compound_predicates_are_not_conceptual_differences(source):
    claim = Claim("definition", source)
    errors = bind(source, claim, "乙", "CLASSIFICATION", polarity="EXCLUDED")
    assert errors == ["EXCEPTION_OMISSION"]


@pytest.mark.parametrize("cell", ["温度 > 0，湿度 < 2", "“甲”、“乙”"])
def test_preserve_exact_antecedent_before_enumeration(cell):
    row = f"| {cell} | 使用丁 |"
    claim = Claim("definition", row, (cell,))
    assert not bind(row, claim, "使用丁")
    assert bind(row, replace(claim, conditions=(cell[:2],)), "使用丁") == ["CONDITION_OMISSION"]


def test_r1_compound_unit_isolation_and_suffixed_owner_scope():
    # Compound units like km/h and °C isolate peer precision ownership.
    source_speed = "Mass (kg); Speed (km/h) has precision 2 decimals"
    claim_mass = Claim("definition", source_speed, target="Mass", precision="2 decimals")
    assert bind(source_speed, claim_mass, "2 decimals", "FACT", "Mass") == [
        "FORMULA_OR_UNIT_DRIFT"
    ]
    source_temp = "Mass (kg); Temperature (°C) has precision 2 decimals"
    assert bind(source_temp, claim_mass, "2 decimals", "FACT", "Mass") == [
        "FORMULA_OR_UNIT_DRIFT"
    ]
    # Suffixed-owner proof rejects contradictory unit in scope.
    source = "甲项 U = x + y"
    formula = Claim(
        "formula",
        source,
        formula="x + y",
        object_name="甲项 U",
        target="甲项",
        unit="U",
        scope="甲项单位为V",
    )
    assert bind(source, formula, "U", "UNIT", "甲项") == ["FORMULA_OR_UNIT_DRIFT"]


def test_r2_reference_scope_cannot_contradict_destination():
    source = "见[甲项](./a.md)。另见[乙项](./b.md)。"
    claim = Claim("reference", "[甲项](./a.md)", scope="见[甲项](./b.md)")
    assert bind(source, claim, "甲项", "REFERENCE") == ["MISSING_OBLIGATION"]


def test_r3_numbered_formula_list_allows_subset():
    assert not structured_defects("① F(x)；② G(y)", "F(x)", allow_subset=True)
    assert structured_defects("① F(x)；② G(y)", "F(x)", allow_subset=False)


def test_production_rule_shapes_pass_case_placeholder_and_difference():
    defaults = frozenset({"unit", "precision", "grain"})
    # B1: production Rule has populated scope, defaulted unit="不适用", and fallback in exceptions.
    sql = "SUM(CASE WHEN x=1 THEN y ELSE 0 END)"
    exc = "条件未成立时，每行以 0 参与求和（ELSE 0）。"
    prod_formula = Claim(
        "formula",
        sql,
        exceptions=(exc,),
        formula=sql,
        scope="全局",
        unit="不适用",
        precision="不适用",
        grain="不适用",
        defaulted_fields=defaults,
    )
    assert not bind(sql, prod_formula, None, "FORMULA")

    # B6: production Rule for table placeholder with populated scope and defaulted fields.
    table = "| 甲 | 乙 | 丙 |\n| --- | --- | --- |\n| x | 仅甲 | — |\n| y | 不限 | z |"
    prod_placeholder = Claim(
        "definition",
        table,
        target="x",
        scope="全局",
        unit="不适用",
        precision="不适用",
        grain="不适用",
        defaulted_fields=defaults,
    )
    assert not bind(table, prod_placeholder, "—", "NEGATION", "x", "EXCLUDED")
    assert bind(
        table, replace(prod_placeholder, scope="不限"), "—", "NEGATION", "x", "EXCLUDED"
    ) == ["EXCEPTION_OMISSION"]

    # B10: production Rule for standalone conceptual distinction with populated scope & defaults.
    diff_src = "甲与乙不同。"
    prod_diff = Claim(
        "definition",
        diff_src,
        target="甲",
        object_name="甲",
        scope="全局",
        unit="不适用",
        precision="不适用",
        grain="不适用",
        defaulted_fields=defaults,
    )
    assert not bind(diff_src, prod_diff, "乙", "CLASSIFICATION", "甲", "EXCLUDED")
