"""Frozen declarations may contribute private evidence or disclosure-safe prose."""

import pytest
from test_verified_variant_evidence import verified
from test_wave14a_filter_field_labels import COLUMNS, PAIR, TABLE, snapshot

from semantica_agent.modules.distillation.native_plan import NativePlan
from semantica_agent.modules.distillation.sql_variant_admission import PinnedZoneBCatalog

TARGET = "指标甲"
OWNER = "口径变体：指标甲"
ROW = "| col_a | ✅ | GROUP BY | — |"
BULLET = "- Dependency Field: `col_a`"


def build_section(
    title, assertion, *, raw=None, scope=None, between=(), excluded=(), label="甲类别",
    rival=None, dropped=(), before=(), formula=None, columns=None,
    root_heading=OWNER, owner_scope=OWNER,
):
    lines = [f"# {root_heading}", *before, "SUM(col_c)", f"table: {TABLE}", *between]
    claims = [
        verified(kind, lines[i], i + 1, target=TARGET, applicable_scope=owner_scope, unit="不适用")
        for i, kind in enumerate(("formula", "definition"), len(before) + 1)
    ]

    def add_rival():
        lines.append("AVG(col_b)")
        claims.append(
            verified("formula", lines[-1], len(lines), target="指标乙", applicable_scope=OWNER,
                     unit="不适用")
        )
    if rival == "before":
        add_rival()
    raw = raw or assertion
    if not raw.startswith("#"):
        lines.append(f"## {title}")
    if rival == "inside":
        add_rival()
    start = len(lines) + 1
    lines.extend(raw.splitlines())
    if rival == "after":
        add_rival()
    claims.append(
        verified(
            "definition",
            assertion,
            start,
            formula=formula,
            raw=raw,
            target=TARGET,
            unit="不适用",
            object="col_a" if assertion == ROW else TARGET,
            applicable_scope=scope or title,
        )
    )
    table = snapshot({"col_a": {"comment": label}})
    if columns:
        table["columns_json"] = table["columns_json"].replace("col_a", columns)
    catalog = PinnedZoneBCatalog.from_tables(
        [table], b_snapshot_ref="pin", project_id="demo"
    )
    plan = NativePlan(
        {},
        claims,
        True,
        zone_b_catalog=catalog,
        document_texts={PAIR: "\n".join(lines)},
        dropped_filter_lines={PAIR: set(dropped)},
        excluded_spans={TARGET: {(*PAIR, i, i) for i in excluded}},
    )
    plan.build()
    return plan


@pytest.mark.parametrize(
    "title,bullet", [("时间语义", "- 依赖字段: `col_a`"), ("Time semantics", BULLET)]
)
@pytest.mark.parametrize("combined", [True, False])
def test_private_dependency_on_pinned_non_predicate_column(title, bullet, combined):
    plan = build_section(title, f"## {title}\n{bullet}" if combined else bullet)
    assert not plan.review_blockers and plan.docs
    assert plan.claims[-1].ref == plan.claims[0].ref
    assert not any(name in str(plan.docs) for name in COLUMNS)


def assert_blocked(plan):
    claim = plan.claims[-1]
    assert claim.destination == "review_blocker"
    assert claim.blocker_code == "BUSINESS_RULE_UNSUPPORTED"
    assert not claim.ref and not claim.mapping_refs
    assert any(b["code"] == claim.blocker_code for b in plan.review_blockers)
    assert not plan.physical and not plan.bindings
    assert not any(name in str(plan.docs) for name in (*COLUMNS, "甲类别", "missing_col"))
    if any(c.statement.target != TARGET for c in plan.claims):
        assert all(not c.ref for c in plan.claims if c.statement.target == TARGET)
        assert all(a.name != TARGET for a in plan.assets.values())
    else:
        assert not plan.docs


def test_grouping_uses_actual_row_in_multi_line_anchor():
    title = "维度可拆解性"
    raw = f"## {title}\n| 字段 | 支持 | 方法 | 说明 |\n|---|---|---|---|\n{ROW}"
    plan = build_section(title, ROW, raw=raw)
    assert not plan.review_blockers and plan.docs
    assert plan.assets[plan.claims[-1].ref].payload["description"] == "可按甲类别分组。"
    assert not any(name in str(plan.docs) for name in COLUMNS)
    assert_blocked(build_section(title, ROW, raw=raw, excluded=[7]))
    assert_blocked(build_section(title, ROW, raw=raw, label="col_b"))


@pytest.mark.parametrize(
    "title", ["仅统计有效记录", "where x", "SUM(x)", "No data", "x > y", "不包含甲",
              "区域甲", "DISTINCT x", "忽略甲"]
)
def test_substantive_heading_cannot_be_discarded(title):
    assert_blocked(build_section(title, f"## {title}\n{BULLET}", scope=OWNER))


def test_scope_and_anchor_must_be_proven():
    title = "时间语义"
    combined = f"## {title}\n{BULLET}"
    for changes in (
        dict(raw=BULLET),
        dict(raw=f"{BULLET}\n## {title}"),
        dict(scope="其他范围"),
        dict(between=["## 仅限甲"], raw=f"### {title}\n{BULLET}"),
        dict(between=["# 其他篇章"]),
        dict(excluded=[5]),
        dict(rival="before"),
        dict(raw=f"## {title}\n仅限甲\n{BULLET}"),
    ):
        assert_blocked(build_section(title, combined, **changes))
    assert_blocked(build_section("区域甲", BULLET))
    assert_blocked(build_section(title, "- 依赖字段: `missing_col`"))


def test_exact_scope_accepts_single_presentation_heading():
    plan = build_section("Summary", f"###### Summary\n\n{BULLET}", scope=OWNER)
    assert plan.docs and plan.claims[0].ref == plan.claims[-1].ref


def test_two_direct_sources_are_retained_separately():
    lines = [f"- 依赖字段: `{field}`" for field in ("missing_a", "missing_b")]
    claims = [verified("definition", text, n, target=TARGET, unit="不适用")
              for n, text in enumerate(lines, 1)]
    plan = NativePlan({}, claims, True, document_texts={PAIR: "\n".join(lines)})
    plan.build()
    assert_blocked(plan)
    report, = plan.blocker_diagnostics.values()
    assert report["collateral_count"] == 0
    assert [item["sources"][0].start_line for item in report["direct"]] == [1, 2]
    assert all(item["codes"] == ("BUSINESS_RULE_UNSUPPORTED",) for item in report["direct"])


def definition(assertion, *, raw=None, document=None, mappings=(), **changes):
    peer = verified(
        "definition", assertion, raw=raw, target=TARGET, object=TARGET, unit="不适用", **changes
    )
    peer.mapping_evidence = list(mappings)
    catalog = PinnedZoneBCatalog.from_tables(
        [snapshot({})], b_snapshot_ref="pin", project_id="demo"
    )
    plan = NativePlan({}, [peer], True, document_texts={PAIR: document or raw or assertion},
                      zone_b_catalog=catalog)
    plan.build()
    assert peer.statement.assertion == assertion
    return plan


@pytest.mark.parametrize(
    "tail",
    [
        "，对应 `db.tbl.col_val`",
        " (mapped to tbl.col_val)",
        ", corresponding to `db.tbl.col_val`",
        "（来自 tbl.col_val）",
    ],
)
@pytest.mark.parametrize("outer", [True, False])
def test_only_physical_attribution_is_private(tail, outer):
    description = "当前视图中的业务含义，不包含例外项"
    body = f"{TARGET} | {description}{tail}"
    raw = f"| {body} |"
    plan = definition(raw if outer else body, raw=raw, conditions=["仅限甲"], exceptions=["排除乙"])
    assert not plan.review_blockers and plan.docs
    entry = plan.assets[plan.claims[0].ref].payload
    assert entry["description"] == description
    assert entry["conditions"] == ["仅限甲"] and entry["exceptions"] == ["排除乙"]
    assert "tbl" not in str(plan.docs) and "col_val" not in str(plan.docs)


@pytest.mark.parametrize(
    "body",
    [
        "，对应 db.tbl.col_val",
        "业务含义，不对应 db.tbl.col_val",
        "业务含义，对应 db.tbl.col_val > 1",
        "业务含义，对应 SUM(tbl.col_val)",
        "业务含义，对应 tbl.one，来自 tbl.two",
        "业务含义 x = y，对应 tbl.col_val",
        "业务含义 col_val，对应 tbl.col_val",
        "业务含义，对应 tbl.col_val WHERE x",
        "业务含义，并不是（对应 db.tbl.col_val）",
        "Meaning unless (from db.tbl.col_val)",
        "Meaning only if required (from db.tbl.col_val)",
        "Meaning does **not** (from db.tbl.col_val)",
        "业务含义，只有甲（对应 db.tbl.col_val）",
        "Meaning does not correspond, from db.tbl.col_val",
        "SELECT foo bar, FROM db.tbl.col_val",
        r"业务含义，使用 col\_val，对应 db.tbl.col_val",
        "业务含义，来自 aa&#46;bb，对应 db.tbl.col_val",
        "业务含义，对应 tbl.col_val | 额外说明",
    ],
)
def test_unsafe_or_ambiguous_decomposition_blocks(body):
    plan = definition(f"{TARGET} | {body}")
    assert_blocked(plan)


def test_english_definition_and_reference_restrictions():
    description = "Business meaning in dashboard"
    text = f"{TARGET} | {description}, corresponds to tbl.col_val"
    plan = definition(text)
    assert plan.assets[plan.claims[0].ref].payload["description"] == description
    assert_blocked(definition(text, conditions=["col_val"]))
    assert_blocked(definition(text, exceptions=["tbl"]))
    assert_blocked(definition(text, applicable_scope="col_val"))
    assert_blocked(definition(text.replace(TARGET, "其他对象")))


def test_attribution_requires_exact_row_and_frozen_source():
    text = f"{TARGET} | 业务含义，对应 db.tbl.col_val"
    for changes in (
        dict(raw="否定" + text),
        dict(document=text + "例外"),
        dict(raw=text + " | 例外 |"),
    ):
        assert_blocked(definition(text, **changes))


@pytest.mark.parametrize("scope", [OWNER, "全部", "不适用"])
@pytest.mark.parametrize("assertion", [ROW, BULLET])
def test_ancestors_on_both_sides(scope, assertion):
    for ancestor in ("## 区域甲", "## Scope Beta", "## 仅限甲"):
        assert_blocked(build_section(ancestor[3:], assertion, scope=scope))
        raw = f"{ancestor}\n### 时间语义\n{assertion}"
        assert_blocked(build_section("时间语义", assertion, scope=scope, raw=raw))
        assert_blocked(build_section("时间语义", assertion, scope=scope, before=[ancestor]))
    for heading in ("# 其他篇章", f"# {OWNER}"):
        assert_blocked(build_section("时间语义", assertion, scope=scope, between=[heading]))


@pytest.mark.parametrize("fence", ["```", "~~~"])
@pytest.mark.parametrize("title,assertion", [("时间语义", BULLET), ("维度可拆解性", ROW)])
def test_closed_sibling_and_fenced_headings_do_not_govern(title, assertion, fence):
    plan = build_section(title, assertion, before=["## 计算表达式"], between=[
        "## 筛选值分布（多值组合 = 口径不固定，编排器需验证）", fence + "md",
        "# 其他篇章", "## 区域甲", fence,
    ])
    assert plan.docs and not plan.review_blockers
    assert not any(name in str(plan.docs) for name in COLUMNS)


@pytest.mark.parametrize("rival", ["before", "inside", "after"])
@pytest.mark.parametrize("assertion", [ROW, BULLET])
@pytest.mark.parametrize("scope", [OWNER, "时间语义"])
def test_rival_anywhere_in_section(rival, assertion, scope):
    assert_blocked(build_section("时间语义", assertion, rival=rival, scope=scope))


@pytest.mark.parametrize("key", ["excluded", "dropped"])
@pytest.mark.parametrize("number", [1, 2, 5, 6, 7])
@pytest.mark.parametrize("assertion", [BULLET, f"### 时间语义\n{BULLET}", ROW])
def test_every_supporting_line_must_be_eligible(key, number, assertion):
    raw = f"## 说明\n### 时间语义\n{assertion.splitlines()[-1]}"
    assert_blocked(build_section("时间语义", assertion, raw=raw, before=["## 公式"],
                                 **{key: [number]}))


def test_discovery_survives_rejected_heading():
    plan = build_section("仅限甲", "## 仅限甲\n- 依赖字段: `missing_col`")
    assert "missing_col" in plan.restricted_identifiers
    assert_blocked(plan)
    report, = plan.blocker_diagnostics.values()
    assert report["collateral_count"] == 2
    direct, = report["direct"]
    assert direct["codes"] == ("BUSINESS_RULE_UNSUPPORTED",)
    assert direct["sources"] == tuple(plan.claims[-1].spans())


@pytest.mark.parametrize("suffix", ["，排除乙", "（不适用）", "，或 other.column"])
def test_qualified_private_field(suffix):
    assert_blocked(build_section("时间语义", f"| 依赖字段 | col_a{suffix} |"))


def test_competing_dependency_in_one_anchor():
    raw = BULLET + "\n" + BULLET.replace("col_a", "col_b")
    assert_blocked(build_section("时间语义", BULLET, raw=raw))


def test_case_insensitive_pinned_field():
    plan = build_section("时间语义", BULLET, columns="COL_A")
    assert plan.docs and plan.claims[-1].ref == plan.claims[0].ref


@pytest.mark.parametrize(
    "assertion",
    [
        "## 仅限甲\n- **依赖字段**: `missing_col`",
        "## 仅限甲\n- **依赖字段**: missing_col",
    ],
)
def test_discovery_survives_markdown_emphasized_caption(assertion):
    plan = build_section("仅限甲", assertion)
    assert "missing_col" in plan.restricted_identifiers
    assert_blocked(plan)


@pytest.mark.parametrize("assertion", [ROW, BULLET])
def test_default_scope_cannot_discard_substantive_h1(assertion):
    assert_blocked(
        build_section(
            "时间语义", assertion, scope="全部", root_heading="仅限甲", owner_scope="全部"
        )
    )


@pytest.mark.parametrize("scope", ["维度可拆解性", OWNER])
@pytest.mark.parametrize("formula", ["SUM(col_b)", "AVG(col_b)"])
def test_grouping_cannot_erase_formula(scope, formula):
    assert_blocked(build_section("维度可拆解性", ROW, scope=scope, formula=formula))


def test_grouping_cannot_erase_disagreement():
    raw = ROW + "\n" + ROW.replace("✅", "❌")
    assert_blocked(build_section("维度可拆解性", ROW, raw=raw))


TEXT = f"{TARGET} | 业务含义，对应 db.tbl.col_val"


def test_conflicting_anchor():
    assert_blocked(definition(TEXT, raw=TEXT + "\n" + TEXT.replace("col_val", "other_val")))


def test_matching_mapping_keeps_the_same_column():
    text = TEXT.replace("db.tbl.col_val", "ns.raw_source.col_b")
    plan = definition(text, mappings=[dict(proposed_table_ref=TABLE, proposed_column="col_b")])
    assert not plan.review_blockers
    ref, = plan.claims[0].mapping_refs
    assert ref in plan.physical
    ontology, = [doc for path, doc in plan.docs.items() if path.startswith("ontology/")]
    assert not any(name in str(ontology) for name in COLUMNS)
    assert "col_b" in str(plan.docs) and "col_a" not in str(plan.docs)


def test_conflicting_mapping_candidates():
    wrong = dict(proposed_table_ref=TABLE, proposed_column="col_b")
    right = dict(proposed_table_ref="db.tbl", proposed_column="col_val")
    for mappings in ([wrong], [right, wrong], [right | {"verified_b_column_name": "other"}],
                     [right | {"proposed_table_ref": "other.tbl"}],
                     [right | {"proposed_column": "other"}],
                     [right | {"proposed_columns": ["col_val", "other"]}]):
        assert_blocked(definition(TEXT, mappings=mappings))


@pytest.mark.parametrize("changes", [
    dict(conditions=["x IS NULL"]), dict(exceptions=["x IN (1, 2)"]),
    dict(display_label="x IS NULL"), dict(applicable_scope="x IN (1, 2)"),
    dict(conditions=[r"col\_val"]), dict(exceptions=["aa&#46;bb"]),
    dict(conditions=["x &#73;S NULL"]), dict(display_label=r"aa\.bb"),
])
def test_all_attributed_fields_are_strict(changes):
    assert_blocked(definition(TEXT, **changes))
