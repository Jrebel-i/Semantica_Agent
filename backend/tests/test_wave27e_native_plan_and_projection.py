"""Wave 27-E through synthetic frozen documents and pinned catalogs."""

import pytest
from test_wave19g_native_projection import HEADER, PAIR, SQL, TEST, build, claim
from test_wave22f_native_settlement import CATALOG, FIELD, TABLE, assert_unsupported, settle
from test_wave24d_native_unlock import FRONT, PATH, assert_emitted
from test_wave25d_native_settlement import description
from test_wave26d_native_unpack_meta_case_prov import CHECK, DEFINITION, EXCLUDE, LIMIT, TAG

from semantica_agent.modules.distillation.native_plan import (
    Claim,
    NativePlan,
    PlanBlocker,
    _public_formula_annotations,
)

CASE = "CASE WHEN 条件不为 TRUE 时，ELSE 0"
ROW = "当 `col_a` 的 IN 判断未判定为真时，该记录对甲项汇总的贡献值为 0。"
EXCLUSION = TEST.replace(" IN", " NOT IN") + " 的记录不计入 col_b；"
WHEN = f"WHEN {TEST} THEN col_b"


@pytest.mark.parametrize(
    "note",
    [
        CASE,
        ROW,
        CASE.replace("ELSE", "记录对属性甲总和的求和项取"),
        EXCLUSION + ROW,
        EXCLUSION.replace("col_b", "甲项") + CASE,
    ],
)
def test_exact_sum_annotations_are_private(note):
    plan = build(sql=SQL, conditions=[WHEN], exceptions=[note])
    assert_emitted(plan, "pending_metrics", {"col_a", "col_b"})
    assert note not in str(plan.docs) and plan.claims[0].statement.conditions == [WHEN]


@pytest.mark.parametrize(
    "note",
    [
        "WHEN " + WHEN,
        WHEN + " -- x",
        WHEN.replace("col_b", "col_a"),
        ROW.replace("甲项", "乙项"),
        ROW.replace("col_a", "col_b"),
        CASE + "另需核验",
        EXCLUSION.replace("V1", "V3") + CASE,
        EXCLUSION.replace("col_b", "乙项") + ROW,
    ],
)
def test_mismatched_annotation_blocks(note):
    plan = (
        build(sql=SQL, conditions=[note]) if "THEN" in note else build(sql=SQL, exceptions=[note])
    )
    assert not plan.docs and plan.claims[0].blocker_code == "PUBLIC_TEXT_UNSAFE"


@pytest.mark.parametrize("note", [CASE, ROW, EXCLUSION + ROW])
def test_sum_annotations_require_pinned_single_branch(note):
    for sql in (
        SQL.replace("SUM", "AVG"),
        "SUM(col_b)",
        SQL.replace("col_b", "col_z"),
        SQL.replace("ELSE", "WHEN col_a = 'V3' THEN col_b ELSE"),
    ):
        plan = build(sql=sql, exceptions=[note])
        assert not plan.docs and plan.claims[0].blocker_code == "PUBLIC_TEXT_UNSAFE"
    peer = claim("definition", "甲项说明", 1, exceptions=[note])
    settle([peer.statement.assertion], [peer])
    assert peer.blocker_code == "PUBLIC_TEXT_UNSAFE"
    for quote in ("'", '"'):
        literal = note.replace(quote, quote * 2)
        rule = claim(
            "formula", "SUM(col_b)", 1, conditions=[f"col_a = {quote}{literal}{quote}"]
        ).statement
        before = rule.model_dump(include={"conditions", "exceptions", "formula"})
        public = _public_formula_annotations(rule)
        assert public.model_dump(include=set(before)) == before


def test_equality_exclusion_rejected_and_negative_decimal_is_exact():
    sql = SQL.replace(TEST, "col_a = 'V1'")
    note = "col_a <> 'V1' 的记录不计入甲项；" + CASE
    assert build(sql=sql, exceptions=[note]).claims[0].blocker_code == "PUBLIC_TEXT_UNSAFE"
    negative = SQL.replace("ELSE 0", "ELSE -2.5")
    assert_emitted(
        build(sql=negative, exceptions=[ROW.replace("0", "-2.5")]),
        "pending_metrics",
        {"col_a", "col_b"},
    )
    for item in (EXCLUSION + CASE.replace("0", "-2.5"), ROW.replace("0", "-2.50")):
        plan = build(sql=negative, exceptions=[item])
        assert plan.claims[0].blocker_code == "PUBLIC_TEXT_UNSAFE"


def test_metadata_owner_is_the_verified_companion_only():
    raw = DEFINITION + LIMIT
    lines = [FRONT, raw, "乙项说明"]
    for obj in ("丙项", "乙项"):
        a = claim("definition", DEFINITION, 5, raw=raw)
        b = claim("definition", lines[-1], 6, object=obj)
        c = claim(
            "boundary", LIMIT, 5, raw=raw, object="乙项", conditions=[CHECK], exceptions=[EXCLUDE]
        )
        if obj == "乙项":
            with pytest.raises(PlanBlocker) as err:
                settle(lines, [a, b, c])
            assert err.value.code == "OWNER_AMBIGUOUS"
        else:
            plan = settle(lines, [a, b, c])
            assert (
                plan.assets[a.ref].payload["concept_refs"]
                == plan.assets[c.ref].payload["concept_refs"]
            )


@pytest.mark.parametrize("scope", ["不适用", "全部"])
@pytest.mark.parametrize("raw", ["# 甲项", "## 甲项", "甲项", "# 乙项"])
def test_only_verified_h1_yields_to_substantive_definition(raw, scope):
    lines = [raw, "甲项完整说明", "仅限甲项"]
    a = claim("definition", "甲项", 1, raw=raw, applicable_scope="全部")
    b = claim("definition", lines[1], 2)
    c = claim("boundary", lines[2], 3, applicable_scope=scope)
    if raw != "# 甲项":
        with pytest.raises(PlanBlocker) as err:
            settle(lines, [a, b, c])
        assert err.value.code == "OWNER_AMBIGUOUS"
        return
    plan = settle(lines, [a, b, c])
    refs = [plan.assets[p.ref].payload["concept_refs"] for p in (a, b, c)]
    assert refs[0] != refs[1] == refs[2]


@pytest.mark.parametrize(
    "kind,obj", [("definition", "甲项"), ("definition", "解析方式与来源"), ("enum", "置信度")]
)
def test_exact_heading_recovers_bare_technical_body(kind, obj):
    raw = "## 置信度\n- " + TAG
    peer = claim(kind, TAG, 2, raw=raw, object=obj)
    plan = settle(["甲项说明", raw], [claim("definition", "甲项说明", 1), peer])
    assert peer.destination == "skip" and plan.docs and TAG not in str(plan.docs)


def test_explicit_key_and_duplicate_enum_retain_one_substantive_owner():
    raw = "## 置信度\n- " + TAG
    peers = [
        claim("definition", "甲项说明", 1),
        claim("definition", "置信度：" + TAG.replace("`", ""), 2, raw=raw, object="置信度"),
        claim("enum", TAG, 2, raw=raw, object="置信度"),
    ]
    plan = settle(["甲项说明", raw], peers)
    assert not plan.review_blockers and plan.docs
    assert [p.destination for p in peers] == ["rule", "skip", "skip"]
    assert TAG not in str(plan.docs)


@pytest.mark.parametrize(
    "before,after,body,owner",
    [
        ("```", "```", TAG, True),
        ("", "  必须核验", TAG, True),
        ("", "", TAG, False),
        ("", "", TAG + "。", True),
        ("", "", "表达式归一化可能丢失边界情况", True),
        ("", "", "甲项说明", True),
    ],
)
def test_incomplete_or_unowned_provenance_is_not_skipped(before, after, body, owner):
    raw = "## 置信度\n- " + body
    peer = claim("enum", TAG if body.startswith(TAG) else body, 3, raw=raw, object="置信度")
    owners = [claim("definition", "甲项说明", 1)] if owner else []
    assert_unsupported(settle(["甲项说明", before, raw, after], [*owners, peer]))


GROUP = "维度可拆解性：维度 col_a，可拆 ✅，来源 GROUP BY，限制 —"
CAPABILITY = f"## 维度可拆解性\n{HEADER}\n|---|---|---|---|\n| col_a | ✅ | GROUP BY | — |"


@pytest.mark.parametrize("source", ["GROUP BY", "字段推断"])
@pytest.mark.parametrize(
    "text",
    [
        GROUP,
        "维度可拆解性：col_a 可拆，来源为 GROUP BY；限制栏为 —，未列明限制。",
        "维度可拆解性：col_a 可拆，来源为 GROUP BY；限制栏未列出限制。",
    ],
)
def test_structured_group_requires_verified_table(text, source):
    plan = build(extra=text.replace("GROUP BY", source), raw=CAPABILITY.replace("GROUP BY", source))
    assert description(plan) == "可按属性甲分组。" and "col_a" not in str(plan.docs)


@pytest.mark.parametrize(
    "old,new",
    [
        ("—", "仅限甲"),
        ("✅", "❌"),
        ("col_a", "col_b"),
        ("GROUP BY", "字段推断"),
        (HEADER, ""),
        ("## 维度可拆解性", "## 甲项"),
    ],
)
def test_unverified_group_rejected(old, new):
    assert_unsupported(build(extra=GROUP, raw=CAPABILITY.replace(old, new)))
    assert_unsupported(build(extra=GROUP + "，仅限乙项", raw=CAPABILITY))


def test_row_only_anchor_still_checks_frozen_header():
    lines = CAPABILITY.splitlines()

    def prepend(peers, document):
        document[-1:-1] = lines[:-1]
        peers[-1] = claim("definition", GROUP, len(document), raw=lines[-1])

    assert description(build(extra=GROUP, raw=lines[-1], alter=prepend)) == "可按属性甲分组。"
    assert_unsupported(build(extra=GROUP, raw=lines[-1], alter=prepend, dropped=[5]))


FIRST = f"计算前必须完整读取 `{PATH}` 中的两个组件"
LAST = "只读取文档不代表已验收"


@pytest.mark.parametrize("kind", ["boundary", "exception", "definition"])
@pytest.mark.parametrize("marker", ["- ", "* ", "+ ", "1. ", "2) "])
def test_complete_list_obligation_preserves_roles(kind, marker):
    text = f"{marker}{FIRST}；{LAST}。"
    peer = claim(kind, text, 5, conditions=[FIRST], exceptions=[LAST])
    public = assert_emitted(settle([FRONT, text], [peer]), "rule", {PATH})
    assert public["exceptions"] == [LAST] and LAST in public["description"]
    assert public["conditions"] == [FIRST.replace(f"`{PATH}`", "前文元数据项")]


@pytest.mark.parametrize(
    "first,conditions,exceptions",
    [
        (FIRST, [FIRST], []),
        (FIRST, [LAST], [FIRST]),
        (FIRST, [FIRST, "另需核验"], [LAST]),
        (FIRST + " - 甲项", [FIRST + " - 甲项"], [LAST]),
    ],
)
def test_incomplete_or_unsafe_list_obligation(first, conditions, exceptions):
    text = f"- {first}；{LAST}。"
    peer = claim("boundary", text, 5, conditions=conditions, exceptions=exceptions)
    assert_unsupported(settle([FRONT, text], [peer]))


(PIN,) = CATALOG.tables
OTHER = PIN.model_copy(update={"table_fqn": "cat.db_b.tbl_b"})
AMBIGUOUS = CATALOG.model_copy(update={"tables": (PIN, OTHER)})
QUALIFIED = f"{TABLE}.{FIELD}"
USE = f"使用 AB 的 `{FIELD}`"
TEXT = f"{USE}；{EXCLUDE}。"


@pytest.mark.parametrize("kind", ["filter", "definition", "boundary", "exception"])
@pytest.mark.parametrize(
    "proof",
    [
        QUALIFIED,
        f"| 来源表 | {TABLE} |\n| 来源字段 | {FIELD} |",
        f"- 来源字段：`{QUALIFIED}`",
        f"| 名称 | 来源表 | 来源字段 |\n|---|---|---|\n| 指标甲 | `{TABLE}` | `{FIELD}` |",
    ],
)
def test_unique_document_column_preserves_qualifier_and_restrictions(kind, proof):
    peer = claim(kind, TEXT, 1, conditions=[USE], exceptions=[EXCLUDE])
    plan = settle([TEXT, proof], [peer], catalog=AMBIGUOUS)
    public = assert_emitted(plan, "rule", {FIELD, *TABLE.split(".")})
    assert public["conditions"] == ["使用 AB 的 属性甲"] and public["exceptions"] == [EXCLUDE]
    assert public["description"] == TEXT.replace(f"`{FIELD}`", "属性甲")
    assert not peer.mapping_refs


@pytest.mark.parametrize(
    "proof",
    [
        "",
        f"```\n{QUALIFIED}\n```",
        f"{QUALIFIED}\ndb_b.tbl_b.{FIELD}",
        f"db_z.tbl_z.{FIELD}",
        "禁止使用 " + QUALIFIED,
        f"| 名称 | 乙项 |\n| 来源表 | {TABLE} |\n| 来源字段 | {FIELD} |",
        f"| 适用范围 | 乙类 |\n| 来源表 | {TABLE} |\n| 来源字段 | {FIELD} |",
    ],
)
def test_no_unique_document_proof(proof):
    assert_unsupported(settle([USE, proof], [claim("filter", USE, 1)], catalog=AMBIGUOUS))


def test_only_nonphysical_uppercase_qualifiers_survive():
    text = USE.replace("AB", "PK")
    plan = settle([text, QUALIFIED], [claim("filter", text, 1)], catalog=AMBIGUOUS)
    assert description(plan) == "使用 PK 的 属性甲"
    for token in ("SUM", "`AB`", "col_z"):
        text = USE.replace("AB", token)
        assert_unsupported(settle([text, QUALIFIED], [claim("filter", text, 1)], catalog=AMBIGUOUS))


@pytest.mark.parametrize("label", ["", "属性乙", "属性甲"])
def test_catalog_label_and_frozen_line_are_both_required(label):
    catalog = type(CATALOG).from_tables(
        [
            dict(
                table_fqn=f"cat.db_{suffix}.tbl_{suffix}",
                project_id="demo",
                batch_id="pin",
                columns=[
                    dict(column_name=FIELD, column_comment=label),
                    dict(column_name="col_b", column_comment="属性乙"),
                ],
            )
            for suffix in ("a", "b")
        ],
        b_snapshot_ref="pin",
        project_id="demo",
    )
    plan = settle(
        [USE, f"db_a.tbl_a.{FIELD}"],
        [claim("filter", USE, 1)],
        dropped=[2] if label == "属性甲" else [],
        catalog=catalog,
    )
    assert_unsupported(plan)


@pytest.mark.parametrize(
    "options",
    [
        dict(conditions=["甲项说明"]),
        dict(exceptions=["不得使用甲项"]),
        dict(conditions=[EXCLUDE], exceptions=[USE]),
        dict(object=FIELD),
    ],
)
def test_document_proof_never_authorizes_extra_fields(options):
    peer = claim("definition", TEXT, 1, **options)
    assert_unsupported(settle([TEXT, QUALIFIED], [peer], catalog=AMBIGUOUS))


def test_verified_mapping_keeps_physical_grain_private():
    table = "cat.db_a.tbl_a"
    catalog = type(CATALOG).from_tables(
        [dict(table_fqn=table, columns=["col_a", "col_b"], grain_candidates=["col_a"])],
        b_snapshot_ref="pin",
    )
    rule = claim("definition", "甲项完整说明", 1, grain="col_a").statement
    peer = Claim(rule, mapping_evidence=[dict(proposed_table_ref=table, proposed_column="col_b")])
    plan = NativePlan({}, [peer], True, zone_b_catalog=catalog)
    plan.build()
    assert peer.mapping_refs and peer.statement.grain == "col_a"
    assert "col_a" not in plan.assets[peer.ref].payload["scope"]


@pytest.mark.parametrize("proof", ["db_a.tbl_a.xxx", "| 物理列 | xxx |"])
def test_catalog_words_need_more_than_a_partial_ledger(proof):
    catalog = type(CATALOG).from_tables(
        [
            dict(
                table_fqn="cat.db_a.tbl_a",
                columns=["AB", "xxx", "col_a"],
                project_id="demo",
                batch_id="pin",
            )
        ],
        project_id="demo",
        b_snapshot_ref="pin",
    )
    text = "甲项表示 AB 和 xxx 的状态。"
    peer = claim("definition", text, 1, target="甲项")
    plan = NativePlan(
        {},
        [peer],
        True,
        zone_b_catalog=catalog,
        evidence_identifiers={"col_a"},
        document_texts={PAIR: text + "\n" + proof},
    )
    plan.build()
    assert_unsupported(plan)


@pytest.mark.parametrize("word", ["物理列", "数据列", "字段", "列名", "来源表", "数据库"])
def test_frozen_business_definition_cannot_override_physical_evidence(word):
    text = f"甲项表示{word} xxx 的状态。"
    peer = claim("definition", text, 1, target="甲项")
    plan = NativePlan(
        {},
        [peer],
        True,
        zone_b_catalog=AMBIGUOUS,
        evidence_identifiers={FIELD},
        document_texts={PAIR: text},
    )
    plan.build()
    assert_unsupported(plan)


@pytest.mark.parametrize("word", ["物理列", "数据列", "字段", "列名", ""])
@pytest.mark.parametrize("mixed", [None, "指标甲", "指标乙"])
def test_catalog_column_never_reaches_public_changes(word, mixed):
    text = f"使用{word} xxx"
    peer = claim("filter", text, 1)
    peers = [peer, claim("definition", USE, 2, target=mixed)] if mixed else [peer]
    plan = settle([text, USE, QUALIFIED], peers, catalog=AMBIGUOUS)
    assert peer.destination == "review_blocker"
    assert "xxx" not in str(plan.docs) and "xxx" not in str(list(plan._changes()))
    if mixed == "指标乙":
        assert plan.assets[peers[1].ref].payload["description"] == "使用 AB 的 属性甲"
        # Recheck the final disclosure gate independently of the initial projection.
        doc = next(doc for path, doc in plan.docs.items() if path.startswith("ontology/"))
        doc["description"] = text
        with pytest.raises(PlanBlocker) as err:
            plan._changes()
        assert err.value.code == "PUBLIC_TEXT_UNSAFE"
    else:
        assert not plan.docs


@pytest.mark.parametrize(
    "other", ["", "db_b.tbl_b.AB", "db_a.tbl_a.AB\ndb_b.tbl_b.AB", "db_a.tbl_a.AB"]
)
def test_all_catalog_tokens_need_same_table(other):
    catalog = type(CATALOG).from_tables(
        [
            dict(
                table_fqn=f"cat.db_{s}.tbl_{s}",
                project_id="demo",
                batch_id="pin",
                columns=[
                    dict(column_name=FIELD, column_comment="属性甲"),
                    dict(column_name="AB", column_comment="属性乙"),
                ],
            )
            for s in "ab"
        ],
        project_id="demo",
        b_snapshot_ref="pin",
    )
    plan = settle([USE, f"db_a.tbl_a.{FIELD}", other], [claim("filter", USE, 1)], catalog=catalog)
    if other == "db_a.tbl_a.AB":
        assert description(plan) == "使用 属性乙 的 属性甲"
    else:
        assert_unsupported(plan)


@pytest.mark.parametrize(
    "proof",
    [
        f"| 适用范围 | 乙类 |\n| 指标甲 | {QUALIFIED} |",
        f"| 适用范围 | 乙类 |\n| 字段 | {QUALIFIED} |",
        f"| 来源表 | db_b.tbl_b |\n| 指标甲 | {QUALIFIED} |",
        f"| 业务域 | 乙类 |\n| 指标甲 | {QUALIFIED} |",
        f"| 目标 | 乙项 |\n| 指标甲 | {QUALIFIED} |",
        f"{QUALIFIED}\n\n| 字段 |\n|---|\n| db_b.tbl_b.{FIELD} |",
        f"{QUALIFIED}\n说明中出现 db_b.tbl_b.{FIELD}。",
        f"{QUALIFIED}\n说明中出现 db_b.tbl_b.{FIELD}.",
        f"{QUALIFIED}\n| 来源表 | {TABLE} |\n| 字段 | {FIELD} 甲项 |",
        f"| 适用范围 | 乙类\n| 指标甲 | {QUALIFIED} |",
        f"{QUALIFIED}\n| 字段 |\n|---|\n| {FIELD} | 甲项 |",
    ],
)
def test_conflicting_or_malformed_block_vetoes_proof(proof):
    assert_unsupported(settle([USE, proof], [claim("filter", USE, 1)], catalog=AMBIGUOUS))


def test_only_relevant_blocks_require_all_frozen_lines():
    proof = f"| 适用范围 | 变体分类 |\n| 指标甲 | {QUALIFIED} |"
    unrelated = "| 来源表 | db_b.tbl_b |\n| 来源表 | db_a.tbl_a |\n| 字段 | col_b |"
    for dropped in ([2], [5]):
        plan = settle(
            [USE, proof, "", unrelated],
            [claim("filter", USE, 1)],
            catalog=AMBIGUOUS,
            dropped=dropped,
        )
        if dropped == [2]:
            assert_unsupported(plan)
        else:
            assert description(plan) == "使用 AB 的 属性甲"


def test_structural_checks_scale_linearly(monkeypatch):
    checks = 0
    original = NativePlan._structural_line_allowed

    def counted(*args):
        nonlocal checks
        checks += 1
        return original(*args)

    monkeypatch.setattr(NativePlan, "_structural_line_allowed", counted)
    lines = [USE, "| 来源表 | 字段 |", "|---|---|"] + [f"| {TABLE} | {FIELD} |"] * 100
    plan = settle(lines, [claim("filter", USE, 1)], catalog=AMBIGUOUS)
    assert description(plan) == "使用 AB 的 属性甲"
    assert checks <= 2 * len(lines)


@pytest.mark.parametrize("member", ["1+2", "col_a", "1, ABS(2)", "1, col_b"])
@pytest.mark.parametrize("note", [CASE, ROW, EXCLUSION + ROW])
def test_new_fallback_forms_require_only_literal_members(member, note):
    sql = SQL.replace("'V1', 'V2'", member)
    plan = build(sql=sql, exceptions=[note.replace("'V1', 'V2'", member)])
    assert plan.claims[0].blocker_code == "PUBLIC_TEXT_UNSAFE"


@pytest.mark.parametrize("value", ["'V1的记录不计入'", "'V1的记录不按'", "-1"])
def test_quoted_exclusion_text_is_literal(value):
    sql = SQL.replace("'V1'", value)
    for options in (
        dict(conditions=[WHEN.replace("'V1'", value)]),
        dict(exceptions=[EXCLUSION.replace("'V1'", value) + CASE]),
    ):
        assert_emitted(build(sql=sql, **options), "pending_metrics", {"col_a", "col_b"})


def test_paired_annotation_splits_outside_quoted_semicolon():
    sql = SQL.replace("V1", "V1；V2")
    note = EXCLUSION.replace("V1", "V1；V2") + CASE
    rule = claim("formula", sql, 1, exceptions=[note]).statement
    public = _public_formula_annotations(rule, admitted=True, pinned_pair=True)
    assert public.formula == sql and not public.exceptions
    # The separate SQL admission contract disallows compatibility characters.
    assert not build(sql=sql, exceptions=[note]).docs


def test_parenthesized_when():
    assert_emitted(
        build(sql=SQL, conditions=[f"WHEN({TEST}) THEN col_b"]),
        "pending_metrics",
        {"col_a", "col_b"},
    )


def test_ordinary_exception_is_public_prose():
    note = "不合格的记录不计入统计；需要复核。"
    peer = claim("definition", "甲项说明", 1, exceptions=[note])
    plan = settle([peer.statement.assertion], [peer])
    assert plan.assets[peer.ref].payload["exceptions"] == [note]


@pytest.mark.parametrize(
    "title,detail,changes",
    [
        ("甲项必须人工核验", "甲项完整说明", {}),
        ("乙项", "甲项完整说明", {}),
        ("甲项", "甲项完整说明", dict(business_domain="乙类")),
        ("甲项", "甲项完整说明", dict(applicable_scope="乙类")),
        ("甲项", "乙项说明", {}),
    ],
)
def test_h1_requires_compatible_authenticated_definitions(title, detail, changes):
    lines = ["# " + title, "甲项完整说明", "仅限甲项"]
    peers = [
        claim("definition", title, 1, raw=lines[0], applicable_scope="全部"),
        claim("definition", detail, 2, raw=lines[1], **changes),
        claim("boundary", lines[2], 3),
    ]
    with pytest.raises(PlanBlocker) as err:
        settle(lines, peers)
    assert err.value.code == "OWNER_AMBIGUOUS"


@pytest.mark.parametrize(
    "prefix,indent,bullet",
    [
        ("++", "", ""),
        ("---", "", ""),
        ("", "    ", ""),
        ("", "\t", ""),
        ("", "", "    "),
        ("", "", "\t"),
    ],
)
def test_metadata_requires_exact_unindented_heading_and_body(prefix, indent, bullet):
    raw = f"{indent}## 置信度\n{bullet}- {TAG}"
    peer = claim("definition", prefix + TAG, 2, raw=raw)
    assert_unsupported(settle(["甲项说明", raw], [claim("definition", "甲项说明", 1), peer]))


@pytest.mark.parametrize("body", ["high", TAG])
@pytest.mark.parametrize("owner", ["# 甲项", "甲项说明"])
def test_technical_heading_requires_more_than_a_title(body, owner):
    raw = f"## 置信度\n- {body}"
    peer = claim("definition", body, 2, raw=raw)
    plan = settle([owner, raw], [claim("definition", owner.removeprefix("# "), 1, raw=owner), peer])
    if owner.startswith("#"):
        assert_unsupported(plan)
    else:
        assert peer.destination == "skip" and body not in str(plan.docs)


@pytest.mark.parametrize(
    "conditions,exceptions",
    [
        ([CHECK, FIRST], [LAST]),
        ([FIRST, FIRST, CHECK], [LAST]),
        ([FIRST, CHECK], [LAST, LAST]),
        ([FIRST, CHECK, LAST], [LAST]),
        ([f"{FIRST}；{CHECK}；{LAST}"], [f"{FIRST}；{CHECK}；{LAST}"]),
    ],
)
def test_projected_roles_preserve_order_and_multiplicity(conditions, exceptions):
    text = f"- {FIRST}；{CHECK}；{LAST}。"
    peer = claim("boundary", text, 5, conditions=conditions, exceptions=exceptions)
    assert_unsupported(settle([FRONT, text], [peer]))


def test_repeated_source_clause_preserves_both_occurrences():
    text = f"- {FIRST}；{CHECK}；{CHECK}；{LAST}。"
    peer = claim("boundary", text, 5, conditions=[FIRST, CHECK, CHECK], exceptions=[LAST])
    public = assert_emitted(settle([FRONT, text], [peer]), "rule", {PATH})
    assert public["conditions"][1:] == [CHECK, CHECK]


def test_exception_cannot_introduce_another_key_path():
    other = "不得使用 `col_a.col_b`"
    text = f"- {FIRST}；{other}。"
    front = FRONT.replace("\n---", "\ncol_a: {col_b: 甲项}\n---")
    peer = claim("boundary", text, 6, conditions=[FIRST], exceptions=[other])
    assert_unsupported(settle([front, text], [peer]))


@pytest.mark.parametrize("index", [0, 1, 2, 3, None])
@pytest.mark.parametrize("indent", ["    ", "\t"])
@pytest.mark.parametrize("row_only", [False, True])
def test_capability_rejects_indented_code(index, indent, row_only):
    lines = [
        (indent if index in (None, i) else "") + line
        for i, line in enumerate(CAPABILITY.splitlines())
    ]

    def prepend(peers, document):
        document[-1:-1] = lines[:-1]
        peers[-1] = claim("definition", GROUP, len(document), raw=lines[-1])

    raw = lines[-1] if row_only else "\n".join(lines)
    assert_unsupported(build(extra=GROUP, raw=raw, alter=prepend if row_only else None))


@pytest.mark.parametrize(
    "text,proof",
    [
        ("甲项表示 AB 和 xxx 的状态。", "db_a.tbl_a.col_a"),
        ("甲项表示 xxx 列的值。", ""),
        ("甲项表示数据库中 xxx 的值。", ""),
    ],
)
def test_catalog_column_blocked_even_with_document_lines_and_evidence_identifiers(text, proof):
    from semantica_agent.modules.distillation.native_plan import SourceSpan

    catalog = type(CATALOG).from_tables(
        [
            dict(
                table_fqn="cat.db_a.tbl_a",
                columns=["AB", "xxx", "col_a"],
                project_id="demo",
                batch_id="pin",
            )
        ],
        project_id="demo",
        b_snapshot_ref="pin",
    )
    peer = claim("definition", text, 1, target="甲项")
    doc_text = f"{text}\n{proof}" if proof else text
    doc_lines = {
        PAIR: {
            n: SourceSpan(doc_id=PAIR[0], version_id=PAIR[1], start_line=n, end_line=n)
            for n in range(1, len(doc_text.splitlines()) + 1)
        }
    }
    plan = NativePlan(
        {},
        [peer],
        True,
        zone_b_catalog=catalog,
        evidence_identifiers={"col_a"},
        document_texts={PAIR: doc_text},
        document_lines=doc_lines,
    )
    plan.build()
    assert_unsupported(plan)
    assert "xxx" not in str(list(plan._changes()))


def test_adjacent_table_kv_conflicts_with_following_standalone_qualified_field():
    proof = f"来源表：db_b.tbl_b\n{QUALIFIED}"
    assert_unsupported(settle([USE, proof], [claim("filter", USE, 1)], catalog=AMBIGUOUS))


def test_distinct_object_h1_does_not_block_unique_object_owner_or_crash_without_docs():
    d1 = claim(
        "definition",
        "甲项指核心数值。",
        1,
        target="目标甲",
        object="甲项",
        applicable_scope="范围甲",
    )
    d2 = claim("definition", "# 乙项", 2, target="目标甲", object="乙项", applicable_scope="范围乙")
    b1 = claim(
        "boundary", "甲项不超过上限。", 3, target="目标甲", object="甲项", applicable_scope="范围甲"
    )
    plan = NativePlan(
        {}, [d1, d2, b1], True, document_texts={PAIR: "甲项指核心数值。\n# 乙项\n甲项不超过上限。"}
    )
    plan.build()
    assert b1.destination == "rule"

    t1 = claim("definition", "甲项", 1, raw="# 甲项", applicable_scope="全部")
    t2 = claim("definition", "甲项指核心数值。", 2)
    b2 = claim("boundary", "甲项不超过上限。", 3, applicable_scope="全部")
    no_docs = NativePlan({}, [t1, t2, b2], True)
    with pytest.raises(PlanBlocker) as err:
        no_docs.build()
    assert err.value.code == "OWNER_AMBIGUOUS"


def test_merged_duplicate_provenance_sources_are_skipped():
    doc = "甲项指核心数值。\n## 置信度\n- high\n## 置信度\n- high"
    owner = claim("definition", "甲项指核心数值。", 1, target="甲项", object="甲项")
    p1 = claim("definition", "high", 2, target="甲项", object="甲项", raw="## 置信度\n- high")
    p2 = claim("definition", "high", 4, target="甲项", object="甲项", raw="## 置信度\n- high")
    p1.sources.extend(p2.sources)
    plan = NativePlan({}, [owner, p1], True, document_texts={PAIR: doc})
    plan.build()
    assert p1.destination == "skip"
    assert "high" not in str(list(plan._changes()))


def test_provenance_routes_handles_narrative_claim_on_h1_without_crashing():
    from semantica_agent.modules.distillation.evidence_identity import (
        Narrative,
        semantic_fingerprint,
    )

    doc = "# 甲项\n按顺序核对口径。\n甲项指核心数值。\n## 置信度\n- high"
    narr = claim(
        "definition",
        "按顺序核对口径。",
        1,
        target="甲项",
        object="甲项",
        raw="# 甲项\n按顺序核对口径。",
    )
    narr.statement = Narrative(
        target="甲项",
        assertion="按顺序核对口径。",
        statement_type="process",
        business_domain="域甲",
        applicable_scope="全部",
    )
    narr.sources[0].rules[0]["fingerprint"] = semantic_fingerprint(narr.statement)
    owner = claim("definition", "甲项指核心数值。", 3, target="甲项", object="甲项")
    prov = claim("definition", "high", 4, target="甲项", object="甲项", raw="## 置信度\n- high")
    plan = NativePlan({}, [narr, owner, prov], True, document_texts={PAIR: doc})
    plan.build()
    assert prov.destination == "skip"
    assert "high" not in str(list(plan._changes()))
