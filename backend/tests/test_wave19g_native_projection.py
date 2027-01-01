"""Frozen synthetic documents through admission, private evidence and projection."""

import pytest
from test_verified_variant_evidence import verified

from semantica_agent.core.errors import AppError
from semantica_agent.modules.distillation.evidence_identity import (
    evidence_fingerprint,
    semantic_fingerprint,
)
from semantica_agent.modules.distillation.native_plan import NativePlan, _public_formula_annotations
from semantica_agent.modules.distillation.sql_variant_admission import PinnedZoneBCatalog
from semantica_agent.modules.distillation.synthesis_draft import _unbound_identity
from semantica_agent.modules.semantics.native import validate_tree

PAIR = ("a", "v1")
ROOT = "变体分类：指标甲"
TEST = "col_a IN ('V1', 'V2')"
SQL = f"SUM(CASE WHEN {TEST} THEN col_b ELSE 0 END)"
NOTE = "属性甲条件未判定为真时，取 0"
TITLE = "筛选值分布（多值组合 = 口径不固定，丙项需验证）"
HEADER = "| 维度 | 可拆 | 来源 | 限制 |"
ROW = "| dim_x | ✅ | 字段推断 | — |"
INFERRED = f"## 维度说明\n{HEADER}\n{ROW}"


def claim(kind, text, number, **changes):
    return verified(
        kind,
        text,
        number,
        **(
            dict(
                target="指标甲",
                object="甲项",
                business_domain="甲类",
                unit="不适用",
                applicable_scope="变体分类",
            )
            | changes
        ),
    )


def build(
    *,
    root=ROOT,
    sql="SUM(col_b)",
    conditions=(),
    exceptions=(),
    grain=False,
    extra="",
    raw=None,
    kind="definition",
    scope=ROOT,
    labels=("属性甲", "属性乙"),
    tail="",
    dropped=(),
    alter=None,
    annotations=(),
    extra_columns=(),
    **fields,
):
    lines = ["# " + root, sql, "table: db.tbl_a"]
    claims = [
        claim("formula", sql, 2, conditions=list(conditions), exceptions=list(exceptions)),
        claim("definition", lines[2], 3),
    ]
    if grain:
        lines.append("grain: col_g")
        claims.append(claim("definition", "col_g", 4, raw=lines[-1], grain="col_g"))
    if extra:
        claims.append(
            claim(
                kind,
                extra,
                len(lines) + 1,
                raw=raw,
                applicable_scope=scope,
                conditions=list(annotations),
                **fields,
            )
        )
        lines.extend((raw or extra).splitlines())
    if alter:
        alter(claims, lines)
    columns = [
        dict(column_name=name, column_comment=label)
        for name, label in zip(("col_a", "col_b", "col_g"), (*labels, ""), strict=True)
    ]
    columns.extend(dict(column_name=name) for name in extra_columns)
    catalog = PinnedZoneBCatalog.from_tables(
        [
            dict(
                table_fqn="cat.db.tbl_a",
                project_id="demo",
                batch_id="pin",
                columns=columns,
                grain_candidates=["col_g"],
            )
        ],
        b_snapshot_ref="pin",
        project_id="demo",
    )
    plan = NativePlan(
        {},
        claims,
        True,
        zone_b_catalog=catalog,
        document_texts={PAIR: "\n".join(lines) + tail},
        dropped_filter_lines={PAIR: set(dropped)},
    )
    plan.build()
    return plan


@pytest.mark.parametrize("grain", [True, False])
def test_case_proof(grain):
    plan = build(
        sql=SQL,
        conditions=[TEST, NOTE],
        exceptions=[
            "WHEN 条件为假或未知时，该记录对指标甲汇总的贡献为 0",
            "属性甲条件不为真时，该记录对求和的贡献为 0。",
        ],
        grain=grain,
    )
    assert not plan.review_blockers
    assert plan.claims[0].destination == ("metric" if grain else "pending_metrics")
    assert plan.claims[0].statement.conditions == [TEST, NOTE]
    assert not list(validate_tree(plan.docs, "warehouse"))
    for path, doc in plan.docs.items():
        if path.startswith(("knowledge/", "ontology/")):
            assert TEST not in str(doc) and NOTE not in str(doc)


@pytest.mark.parametrize(
    "extra,scope",
    [
        ("## 时间语义\n- 依赖字段: `col_a`", ROOT),
        ("## 时间语义\n- 依赖字段: `col_a`", "时间语义"),
        (INFERRED, ROOT),
    ],
)
def test_owned_declarations(extra, scope):
    plan = build(extra=extra, scope=scope)
    assert not plan.review_blockers
    assert plan.claims[-1].ref == plan.claims[0].ref
    assert "dim_x" not in str(plan.docs)
    if extra == INFERRED:
        assert "dim_x" in plan.restricted_identifiers
        assert "dim_x" in str(plan.claims[-1].unbound_evidence["rows"])


def test_independent_heading():
    plan = build(
        extra=TITLE,
        raw="## " + TITLE,
        kind="boundary",
        tail="\n| col_a | col_a = 'V1' | 3 | 100% |",
        dropped=[5],
        annotations=["多值组合", "丙项需验证"],
    )
    assert not plan.review_blockers
    assert plan.claims[-1].ref == plan.claims[0].ref
    evidence = plan.claims[-1].unbound_evidence
    assert "100%" not in str(evidence)
    assert evidence["role"] == "exploratory" and evidence["rows"][0]["cells"] == [TITLE]
    assert not evidence["definition"]["filters"] and not plan.claims[-1].delivered_facts
    assert TITLE not in str(plan.docs) and "多值组合" not in str(plan.docs)


@pytest.mark.parametrize("method", ["sum", "avg", "count", "min", "max"])
@pytest.mark.parametrize("caption", ["- 类型:", "- 类型 :", "+ 类型:", "1. 类型:"])
def test_mixed_targets(method, caption):
    text = f"聚合方式：类型: `{method}`"
    originals = [f"- 类型: `{method}`", f"- 聚合: `{method}(...)`"]

    def add(claims, lines):
        merged = claim("definition", text, 5, raw=originals[0], target="指标乙")
        second = claim("definition", text, 6, raw=originals[1], target="指标乙")
        merged.sources.extend(second.sources)
        lines.extend(originals)
        claims.append(merged)

    plan = build(extra=f"{caption} `{method}`", scope="变体分类", alter=add)
    assert method not in plan.restricted_identifiers
    assert not plan.review_blockers and all(c.ref for c in plan.claims)
    for n, (source, raw) in enumerate(zip(plan.claims[-1].sources, originals, strict=True), 5):
        assert source.anchor["start_line"] == source.anchor["end_line"] == n
        assert source.fingerprint == evidence_fingerprint(source.anchor, raw)
    assert {"col_a", "col_b", "db", "tbl_a"} <= plan.restricted_identifiers


@pytest.mark.parametrize(
    "sql",
    [
        SQL.replace("SUM(CASE", "COUNT(DISTINCT CASE"),
        SQL.replace("SUM", "COUNT").replace("END)", "END, col_b)"),
        SQL.replace("ELSE", "WHEN col_b > 1 THEN col_b ELSE"),
    ],
)
def test_unsupported_wrappers_never_discharge_branch(sql):
    rule = claim("formula", sql, 1, exceptions=[NOTE]).statement
    assert _public_formula_annotations(rule, admitted=True) is None


@pytest.mark.parametrize("raw", ["指标乙 = " + SQL, SQL + " -- 甲", SQL.replace("0", "1")])
def test_formula_must_match_entire_frozen_source(raw):
    def replace(claims, lines):
        lines[1] = raw
        claims[0] = claim("formula", SQL, 2, conditions=[TEST, NOTE], raw=raw)

    plan = build(sql=SQL, alter=replace)
    assert plan.review_blockers and not plan.docs


@pytest.mark.parametrize("grain", [True, False])
@pytest.mark.parametrize("prefix,suffix", [("指标乙 = ", ""), ("仅甲项 ", ""), ("", " + 1")])
def test_offsets_cannot_hide_formula_context(grain, prefix, suffix):
    def narrow(claims, lines):
        lines[1] = prefix + SQL + suffix
        source = claims[0].sources[0]
        source.anchor.update(start_offset=len(prefix), end_offset=len(prefix) + len(SQL))
        source.fingerprint = evidence_fingerprint(source.anchor, SQL)

    plan = build(sql=SQL, conditions=[TEST, NOTE], grain=grain, alter=narrow)
    assert plan.review_blockers and not plan.docs


def test_negated_case_preserves_complement_polarity():
    sql = SQL.replace(TEST, "NOT " + TEST)
    plan = build(sql=sql, conditions=["NOT " + TEST], exceptions=[TEST, NOTE])
    assert plan.docs and not plan.review_blockers
    wrong = build(sql=sql, conditions=["NOT " + TEST], exceptions=["NOT " + TEST, NOTE])
    assert wrong.review_blockers and not wrong.docs


@pytest.mark.parametrize(
    "note",
    [
        "条件为假时，取 0",
        "FALSE -> 0",
        "UNKNOWN -> 0",
        "属性乙条件不为真时，取 0",
        "条件不为真时，该记录对指标乙汇总的贡献为 0",
        "条件不为真时，该记录对均值的贡献为 0",
        "条件不为真时，该记录对计数的贡献为 0",
        NOTE.replace("0", "'0'"),
        NOTE.replace("0", "1"),
        NOTE + "；仅甲",
        NOTE + ";",
        NOTE + "--",
        NOTE + "/*甲*/",
        NOTE + "，仅限甲",
        "[甲](col_a=1)",
        "col%5Fa%20%3D%201",
        "仅限甲",
    ],
)
@pytest.mark.parametrize("bucket", ["conditions", "exceptions"])
def test_no_partial_proof(note, bucket):
    plan = build(sql=SQL, **{bucket: [NOTE, note]})
    assert not plan.docs and plan.claims[0].blocker_code == "PUBLIC_TEXT_UNSAFE"


@pytest.mark.parametrize("grain", [True, False])
@pytest.mark.parametrize(
    "subject",
    ["", "条件", "该条件", "上述条件", "此条件", "判断条件", "筛选条件", "col_a", "col_a条件"],
)
def test_exact_contribution(grain, subject):
    note = f"{subject}不为真时，该记录对甲项总和的贡献为 0。"
    plan = build(sql=SQL, exceptions=[note], grain=grain)
    assert plan.docs and not plan.review_blockers and plan.claims[0].statement.exceptions == [note]


@pytest.mark.parametrize("owner,accepted", [("指标甲", True), ("指标乙", False), ("汇总", False)])
def test_bare_case_contribution_needs_exact_owner(owner, accepted):
    note = f"不为真时，该记录对{owner}的贡献为 0"
    rule = claim("formula", SQL[4:-1], 1, exceptions=[note]).statement
    public = _public_formula_annotations(rule, admitted=True)
    assert (public is not None and not public.exceptions) == accepted


@pytest.mark.parametrize("grain", [True, False])
@pytest.mark.parametrize("method", ["COUNT", "AVG", "MIN", "MAX"])
@pytest.mark.parametrize("noun", ["计数", "汇总", "均值"])
def test_non_additive_contribution_blocks(method, noun, grain):
    note = f"不为真时，该记录对{noun}的贡献为 0"
    plan = build(sql=SQL.replace("SUM", method), exceptions=[note], grain=grain)
    assert plan.review_blockers and not plan.docs


@pytest.mark.parametrize("grain", [True, False])
@pytest.mark.parametrize(
    "sql,note,options",
    [
        (SQL.replace("col_a", "col_z"), "col_z不为真时取 0", {}),
        (SQL.replace("col_a", "col_z"), "col_z为假或未知时取 0", {}),
        (SQL, NOTE, dict(extra="属性甲: `col_a`", scope="变体分类", labels=("", "属性乙"))),
        (SQL.replace("ELSE 0", "ELSE col_b+1"), "FALSE OR UNKNOWN -> col_b+1", {}),
    ],
)
def test_fallback_needs_catalog_subject_and_literal(sql, note, options, grain):
    plan = build(sql=sql, conditions=[note], grain=grain, **options)
    assert plan.review_blockers and not plan.docs


@pytest.mark.parametrize("labels", [("", "属性乙"), ("属性甲", "属性甲"), ("属性乙", "属性甲")])
def test_alias_requires_single_resolved_label(labels):
    plan = build(sql=SQL, conditions=[TEST, NOTE], labels=labels)
    assert not plan.docs and plan.review_blockers


def test_multiple_columns_cannot_prove_alias_or_column():
    sql = SQL.replace(TEST, TEST + " AND col_b > 1")
    for subject in ("属性甲", "col_a"):
        rule = claim("formula", sql, 1, conditions=[NOTE.replace("属性甲", subject)]).statement
        assert _public_formula_annotations(rule, admitted=True, allowed_subjects={"属性甲"}) is None


@pytest.mark.parametrize(
    "replacement", [[TEST, NOTE.replace("0", "1")], [], ["仅甲项"], ["不为真时取 0;"]]
)
def test_pending_rechecks_frozen_rule(monkeypatch, replacement):
    mount = NativePlan._mount_unbound_variant
    visited = []

    def altered(self, candidate, *args):
        visited.append(candidate.claim.statement.conditions.copy())
        candidate.claim.statement.conditions[:] = replacement
        return mount(self, candidate, *args)

    monkeypatch.setattr(NativePlan, "_mount_unbound_variant", altered)
    plan = build(sql=SQL, conditions=[TEST, NOTE])
    assert visited == [[TEST, NOTE]] and plan.review_blockers and not plan.docs


@pytest.mark.parametrize("note", ["不为真时取 0;", "FALSE 时取 0"])
@pytest.mark.parametrize("grain", [True, False])
def test_malformed_standalone_branch(note, grain):
    plan = build(sql=SQL, conditions=[note], grain=grain)
    assert plan.review_blockers and not plan.docs


DEPENDENCY = "## 时间语义\n- 依赖字段: `col_a`"


@pytest.mark.parametrize(
    "root",
    [
        "变体分类",
        "变体分类: 指标甲",
        "变体分类:指标甲",
        "变体分类 - 指标甲",
        "变体分类（指标甲）",
        "变体分类(指标甲)",
    ],
)
def test_structural_scope_exact(root):
    plan = build(root=root, extra=DEPENDENCY, scope=root)
    assert not plan.review_blockers and plan.claims[0].ref == plan.claims[-1].ref
    assert plan.claims[0].statement.applicable_scope == "变体分类"


@pytest.mark.parametrize(
    "options",
    [
        dict(root=ROOT + "乙"),
        dict(root="变体分类：指标乙"),
        dict(scope="时间"),
        dict(scope="指标甲"),
        dict(tail="\n# " + ROOT),
        dict(dropped=[1]),
        dict(dropped=[4]),
    ],
)
def test_no_scope_guessing(options):
    plan = build(extra=DEPENDENCY, **options)
    assert plan.claims[-1].blocker_code == "BUSINESS_RULE_UNSUPPORTED"


@pytest.mark.parametrize("scope", ["全部", "不适用"])
def test_default_scope_requires_unique_root(scope):
    def default_owner(claims, lines):
        claims[0] = claim("formula", lines[1], 2, applicable_scope=scope)
        claims[1] = claim("definition", lines[2], 3, applicable_scope=scope)

    options = dict(root="指标说明", extra=DEPENDENCY, scope=scope, alter=default_owner)
    assert not build(**options).review_blockers
    plan = build(**options, tail="\n# 指标说明")
    assert plan.claims[-1].blocker_code == "BUSINESS_RULE_UNSUPPORTED"


@pytest.mark.parametrize(
    "text",
    [
        "忽略甲项分布",
        "禁选甲分布",
        "不算甲项分布",
        "仅限甲类分布",
        "排除乙类分布",
        "必须筛选分布",
        "作废分布",
        "有效分布",
        "保留分布",
        "甲项分布（col_a = 1）",
        "甲项分布（仅甲需验证）",
        "筛选分布（必须验证）",
    ],
)
def test_binding_or_physical_titles_block(text):
    plan = build(extra=text, raw="## " + text, kind="boundary")
    assert not plan.docs and plan.claims[-1].blocker_code == "BUSINESS_RULE_UNSUPPORTED"


@pytest.mark.parametrize(
    "options",
    [
        dict(raw=TITLE),
        dict(raw="    ## " + TITLE),
        dict(annotations=["口径不固定"]),
        dict(raw="## " + TITLE.replace("丙", "乙")),
        dict(raw="## " + TITLE + "\n甲项"),
        dict(extra="筛选值分布"),
        dict(dropped=[4]),
        dict(annotations=["丙项"]),
        dict(annotations=["多值组合", "仅限甲"]),
        dict(annotations=["col_a = 1"]),
        dict(annotations=["多值组合 = 口径不固定"]),
        dict(annotations=["[甲](col_a%3D1)"]),
        dict(alter=lambda claims, lines: claims[-1].sources[0].rules.clear()),
        dict(alter=lambda claims, lines: setattr(claims[-1].sources[0], "fingerprint", "a" * 64)),
    ],
)
def test_heading_must_prove_every_clause(options):
    plan = build(**(dict(extra=TITLE, raw="## " + TITLE, kind="boundary") | options))
    assert not plan.docs and plan.claims[-1].blocker_code == "BUSINESS_RULE_UNSUPPORTED"


@pytest.mark.parametrize("title", ["过滤值频次", "取值分布", "枚举分布", "甲类频率", TITLE])
def test_heading_is_never_a_predicate(title):
    plan = build(
        extra="## " + title,
        kind="boundary",
        grain=True,
        tail="\n| col_a | col_a = 'V1' | 3 | 100% |",
        dropped=[6],
    )
    assert not plan.review_blockers and plan.physical
    assert not any(c.delivered_facts for c in plan.claims)
    assert all(token not in str(plan.docs) for token in ("V1", "100%", title))


@pytest.mark.parametrize(
    "options",
    [
        dict(extra=INFERRED.replace("字段推断", "GROUP BY")),
        dict(extra=INFERRED.replace("字段推断", "字段")),
        dict(extra=INFERRED.replace("—", "仅甲")),
        dict(annotations=["仅甲"]),
        dict(dropped=[5]),
        dict(raw=INFERRED.replace("dim_x", "dim_y")),
        dict(raw=INFERRED + "\n仅甲"),
    ],
)
def test_no_unproved_dimension(options):
    plan = build(**(dict(extra=INFERRED) | options))
    assert not plan.docs and plan.claims[-1].blocker_code == "BUSINESS_RULE_UNSUPPORTED"


@pytest.mark.parametrize(
    "options", [dict(extra=INFERRED), dict(extra="## " + TITLE, kind="boundary")]
)
@pytest.mark.parametrize(
    "metadata",
    [dict(effective_from="2026-01-01"), dict(effective_to="2026-12-31"), dict(precision="整数")],
)
def test_private_observations_reject_execution_qualifications(options, metadata):
    baseline = build(grain=True)
    assert build(grain=True, **options).docs == baseline.docs and baseline.physical
    plan = build(grain=True, **options, **metadata)
    assert plan.claims[-1].blocker_code == "BUSINESS_RULE_UNSUPPORTED"
    assert not plan.claims[-1].ref and not plan.docs


def test_inferred_capability_does_not_change_execution():
    raw = INFERRED.replace(HEADER, HEADER + "\n|---|---|---|---|")
    plan = build(extra=INFERRED, raw=raw, grain=True)
    assert plan.physical and not plan.review_blockers
    assert "dim_x" in plan.restricted_identifiers and "dim_x" not in str(plan.docs)
    assert plan.docs == build(grain=True).docs
    assert not plan.variant_dimension_fields[plan.claims[0].ref]
    assert plan.claims[-1].ref == plan.claims[0].ref


@pytest.mark.parametrize(
    "labels,accepted",
    [(("属性甲", "属性乙"), True), (("属性甲", "属性甲"), False), (("", "属性乙"), False)],
)
def test_grouping_needs_unambiguous_label(labels, accepted):
    plan = build(extra="| col_a | ✅ | GROUP BY | — |", labels=labels)
    assert bool(plan.docs) == accepted
    assert ("可按属性甲分组" in str(plan.docs)) == accepted
    assert "col_a" not in str(plan.docs)


@pytest.mark.parametrize("method", ["sum", "avg", "count", "min", "max"])
def test_method_and_column_are_independently_discovered(method):
    options = dict(extra=f"- 类型: `{method}`", scope="变体分类")
    plan = build(sql=f"{method}(col_b)", **options)
    assert not plan.review_blockers and method not in plan.restricted_identifiers
    physical = build(sql=f"SUM({method})", **options)
    assert method in physical.restricted_identifiers


@pytest.mark.parametrize("token", ["sum", "decimal"])
def test_technical_caption_cannot_exempt_a_pinned_column(token):
    options = dict(extra=f"- 类型: `{token}`", scope="变体分类")
    assert token not in build(**options).restricted_identifiers
    assert token in build(extra_columns=[token], **options).restricted_identifiers


def test_competing_formula_prevents_private_ownership():
    def add(claims, lines):
        lines.append("AVG(col_a)")
        claims.append(claim("formula", lines[-1], len(lines), target="指标乙"))

    plan = build(extra=TITLE, raw="## " + TITLE, kind="boundary", alter=add)
    assert plan.claims[-2].blocker_code == "BUSINESS_RULE_UNSUPPORTED"
    assert not plan.claims[-2].ref


def test_pending_paragraph_requires_complete_source_coverage():
    plan = build(
        sql=SQL, conditions=[TEST, NOTE], kind="boundary", extra="仅甲项", scope="变体分类"
    )
    peer = plan.claims[-1]
    assert peer.paragraph and peer.paragraph_sha256 and not plan.review_blockers
    link = dict(
        fingerprint=semantic_fingerprint(peer.statement),
        rule=peer.statement.model_dump(),
        unbound_variant=peer.unbound_evidence,
        paragraph=peer.paragraph,
        paragraph_sha256=peer.paragraph_sha256,
        topic_binding_required=True,
    )
    (binding,) = plan.bindings

    def identity(topics, **changes):
        return _unbound_identity(
            link | changes, plan.assets[peer.ref], plan.assets, topics, peer.sources[0].anchor
        )

    topic = binding.model_dump()
    assert identity([topic])
    for topics in (
        [],
        [topic | dict(source_evidence_refs=[])],
        [topic | dict(content_sha256="a" * 64)],
    ):
        with pytest.raises(AppError):
            identity(topics)
    with pytest.raises(AppError):
        identity([topic], paragraph="")


def test_r2_boundary_prose_semicolon_prose_and_numbered_paren_caption():
    # Non-heading boundary ending in 频次 must remain a pending business boundary, not intercepted.
    plan = build(extra="仅统计有效甲组的消费频次", kind="boundary")
    assert not plan.review_blockers and plan.docs
    # Ordinary semicolon prose containing 条件 must stay preserved in a pending topic.
    plan_prose = build(sql=SQL, conditions=["仅统计符合条件的甲组;排除乙项"])
    assert not plan_prose.review_blockers and plan_prose.docs
    # Numbered paren technical caption must not contaminate restricted_identifiers.
    plan_cap = build(extra="1) 类型: `sum`", scope="变体分类")
    assert "sum" not in plan_cap.restricted_identifiers
