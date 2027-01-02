"""Synthetic frozen evidence and joint native settlements for Wave 28-E."""

import json

import pytest
from test_wave6e_settlement import narrative
from test_wave19g_native_projection import HEADER, PAIR, SQL, TEST, build, claim
from test_wave22f_native_settlement import assert_unsupported, settle
from test_wave24a_s1_fidelity import mapping
from test_wave25d_native_settlement import description

from semantica_agent.modules.distillation.native_plan import NativePlan
from semantica_agent.modules.distillation.public_projection import InferredDimension, _restricted
from semantica_agent.modules.distillation.sql_variant_admission import PinnedZoneBCatalog

ROW = "| col_a | ✅ | GROUP BY | — |"
NOTE = "指标甲可按 col_a 维度拆解，来源为 GROUP BY，限制栏未列出额外限制。"


@pytest.mark.parametrize(
    "flag,verb,limit,statement",
    [
        ("✅", "可", "—", "限制栏未列出额外限制"),
        ("❌", "不可", "无", "无额外限制"),
        ("✅", "可", "仅限场景甲", "限制为仅限场景甲"),
    ],
)
def test_full_grouping_explanation(flag, verb, limit, statement):
    row = ROW.replace("✅", flag).replace("—", limit)
    note = f"指标甲{verb}按 col_a 维度拆解，来源为 GROUP BY，{statement}。"
    plan = build(extra=row + "：" + note, raw=row)
    assert description(plan) == note.replace("col_a", "属性甲").replace("GROUP BY", "分组子句")
    assert "col_a" not in str(plan.docs)
    assert plan.claims[0].destination == "pending_metrics"


@pytest.mark.parametrize(
    "note",
    [
        NOTE.replace("可按", "不可按"),
        NOTE.replace("指标甲", "指标乙"),
        NOTE.replace("col_a", "col_b"),
        NOTE.replace("GROUP BY", "字段推断"),
        NOTE.replace("限制栏未列出额外限制", "限制为仅限场景甲"),
        NOTE.split("，限制")[0],
        NOTE + "因此适用全部场景。",
        NOTE.replace("可按", "始终可按"),
    ],
)
def test_group_explanation_consumes_every_component(note):
    assert_unsupported(build(extra=ROW + "：" + note, raw=ROW))


@pytest.mark.parametrize("labels", [("", "标签乙"), ("col_b", "标签乙"), ("标签甲", "标签甲")])
def test_grouping_requires_safe_unique_label(labels):
    assert_unsupported(build(extra=ROW + "：" + NOTE, raw=ROW, labels=labels))


@pytest.mark.parametrize(
    "raw",
    [
        ROW.replace("✅", "❌"),
        ROW.replace("col_a", "col_b"),
        ROW.replace("—", "仅限场景乙"),
        ROW.replace("GROUP BY", "字段推断"),
    ],
)
def test_candidate_row_cannot_overwrite_original(raw):
    assert_unsupported(build(extra=ROW + "：" + NOTE, raw=raw))


def test_real_limitation_cannot_be_omitted():
    row = ROW.replace("—", "仅限场景甲")
    assert_unsupported(build(extra=row + "：" + NOTE, raw=row))


USE = "使用 `col_a` 时需核验。"
QUALIFIED = "db_a.tbl_a.col_a"


def catalog(*, ambiguous=False, label="标签甲", second="col_b"):
    return PinnedZoneBCatalog.from_tables(
        [
            dict(
                table_fqn=f"cat.db_{suffix}.tbl_{suffix}",
                project_id="demo",
                batch_id="pin",
                columns=[
                    dict(column_name="col_a", column_comment=label),
                    dict(column_name=second, column_comment="标签乙"),
                ],
            )
            for suffix in ("ab" if ambiguous else "a")
        ],
        project_id="demo",
        b_snapshot_ref="pin",
    )


def merged(peer):
    source = peer.sources[0]
    source.status = "MERGED"
    source.rules[0]["status"] = "MERGED"
    return source


def local(*, marker="- ", change=None, dropped=()):
    text = marker + USE
    raw = "- 说明甲。\n" + text
    peer = claim("boundary", text, 1, raw=raw)
    source = merged(peer)
    link = source.rules[0]
    link.update(source_evidence_refs=[{"lines": [2, 2]}], source_evidence_spans=[text], quote=text)
    if change:
        change(source, link)
    return settle([raw], [peer], catalog=catalog(), dropped=dropped)


@pytest.mark.parametrize("marker", ["- ", "* ", "1. "])
def test_single_line_reference_within_list(marker):
    plan = local(marker=marker)
    assert "使用 标签甲 时需核验" in description(plan)
    assert "col_a" not in str(plan.docs)


@pytest.mark.parametrize(
    "change",
    [
        lambda s, link: link.clear(),
        lambda s, link: link.update(source_evidence_refs=[{"lines": [1, 2]}]),
        lambda s, link: link.update(source_evidence_refs=[{"lines": [1, 1]}]),
        lambda s, link: link.update(quote=USE),
        lambda s, link: link.update(source_evidence_spans=[USE]),
        lambda s, link: link.update(status="QUARANTINED"),
        lambda s, link: setattr(s, "status", "EXCLUDED"),
        lambda s, link: setattr(s, "fingerprint", "x"),
        lambda s, link: link.update(fingerprint="x"),
        lambda s, link: link.update(source_fingerprint="x"),
        lambda s, link: link.update(project_id="乙类"),
        lambda s, link: link.update(version_id="v2"),
        lambda s, link: link.update(doc_id="b"),
        lambda s, link: s.rules.append(dict(link)),
        lambda s, link: [
            link.pop(k) for k in ("quote", "source_evidence_refs", "source_evidence_spans")
        ],
    ],
)
def test_reference_must_be_unique_complete_and_authenticated(change):
    assert_unsupported(local(change=change))


@pytest.mark.parametrize(
    "raw", [f"- {USE}\n- {USE}", f"- 说明甲。\n- {USE}\n  仅限场景甲。", f"```\n- {USE}\n```"]
)
def test_quote_does_not_prove_duplicate_continued_or_fenced_item(raw):
    peer = claim("boundary", "- " + USE, 1, raw=raw)
    merged(peer).rules[0]["quote"] = "- " + USE
    assert_unsupported(settle([raw], [peer], catalog=catalog()))


def test_overlapping_quarantine_cannot_be_discharged_by_quote():
    raw = "- 说明甲。\n- " + USE
    peer = claim("boundary", "- " + USE, 1, raw=raw)
    merged(peer).rules[0]["quote"] = "- " + USE
    plan = NativePlan(
        {},
        [peer],
        True,
        zone_b_catalog=catalog(),
        document_texts={PAIR: raw},
        excluded_spans={"指标甲": {(*PAIR, 2, 2)}},
    )
    plan.build()
    assert_unsupported(plan)


def test_excluded_line_stays_private():
    assert_unsupported(local(dropped=[2]))


def terms(
    header="术语 | 含义",
    *,
    target="指标甲",
    value=QUALIFIED,
    extra="",
    label="标签甲",
    dropped=(),
    status="MERGED",
    **changes,
):
    row = f"| {target} | {value} |"
    owner = claim("definition", row, 3, **changes)
    merged(owner).status = status
    peer = claim("boundary", USE, 5)
    return settle(
        [f"| {header} |", "|---|---|", row, "", USE, extra],
        [owner, peer],
        catalog=catalog(ambiguous=True, label=label),
        dropped=dropped,
    )


@pytest.mark.parametrize("header", ["术语 | 含义", "说法 | 本场景中的含义", "名称 | 说明"])
def test_verified_term_row_only_corroborates_public_label(header):
    plan = terms(header)
    assert not plan.review_blockers and "标签甲" in str(plan.docs)
    assert "col_a" not in str(plan.docs) and not any(c.mapping_refs for c in plan.claims)


@pytest.mark.parametrize(
    "options",
    [
        dict(header="说明 | 名称"),
        dict(target="指标乙"),
        dict(value="见 " + QUALIFIED),
        dict(value="db_a.tbl_a.col_b"),
        dict(value="db_c.tbl_c.col_a"),
        dict(extra="db_b.tbl_b.col_a"),
        dict(label="标签乙"),
        dict(label=""),
        dict(dropped=[1]),
        dict(dropped=[3]),
        dict(status="QUARANTINED"),
        dict(business_domain="乙类"),
        dict(applicable_scope="场景乙"),
    ],
)
def test_unverified_or_conflicting_owner(options):
    assert terms(**options).claims[-1].blocker_code == "BUSINESS_RULE_UNSUPPORTED"


@pytest.mark.parametrize("pointer", [True, False])
def test_multiline_term_table_requires_claim_row_receipt(pointer):
    row = f"| 指标甲 | `{QUALIFIED}` |"
    table = f"| 术语 | 含义 |\n|---|---|\n| 指标乙 | 说明乙 |\n{row}"
    owner = claim("definition", row, 1, raw=table)
    source = merged(owner)
    if pointer:
        source.rules[0].update(source_evidence_refs=[{"lines": 4}], source_evidence_spans=[row])
    plan = settle(
        [table, "", USE], [owner, claim("boundary", USE, 6)], catalog=catalog(ambiguous=True)
    )
    if pointer:
        assert plan.docs and "标签甲" in str(plan.docs) and "col_a" not in str(plan.docs)
    else:
        assert plan.claims[-1].blocker_code == "BUSINESS_RULE_UNSUPPORTED"


def test_term_owner_does_not_cross_document_sections():
    row = f"| 指标甲 | {QUALIFIED} |"
    owner = claim("definition", row, 4)
    merged(owner)
    peer = claim("boundary", USE, 6)
    plan = settle(
        ["# 场景甲", "| 术语 | 含义 |", "|---|---|", row, "# 场景乙", USE],
        [owner, peer],
        catalog=catalog(ambiguous=True),
    )
    assert peer.blocker_code == "BUSINESS_RULE_UNSUPPORTED" and not plan.docs


def test_unverified_term_table_cannot_authenticate_itself():
    table = f"| 术语 | 含义 |\n|---|---|\n| 指标甲 | {QUALIFIED} |"
    assert_unsupported(
        settle([table, "", USE], [claim("boundary", USE, 5)], catalog=catalog(ambiguous=True))
    )


CODE = "SYS-API-DIM-A-FEE-001"


def dimension(name="dim_a", scope="维度可拆解性", *, joint=True, definitions=False, **options):
    row = f"| {name} | ✅ | 字段推断 | — |"
    raw = f"## 维度可拆解性\n{HEADER}\n|---|---|---|---|\n{row}"

    def companions(peers, lines):
        if definitions:
            peers.append(
                claim(
                    "definition",
                    "指标甲",
                    1,
                    raw=lines[0],
                    object="指标甲",
                    applicable_scope="全部",
                )
            )
            lines.extend(["## 场景甲", "指标甲说明"])
            peers.append(
                claim(
                    "definition", lines[-1], len(lines), object="指标甲", applicable_scope="场景甲"
                )
            )
        if joint:
            text = f"核对场景甲编号 {CODE}。"
            lines.append(text)
            peers.append(narrative("process", text, len(lines), target="场景甲"))

    return build(
        extra=row, kind="boundary", object=name, scope=scope, raw=raw, alter=companions, **options
    )


@pytest.mark.parametrize("name", ["dim_a", "dim"])
def test_joint_settlement_keeps_boundary_private_and_public_code_intact(name):
    plan = dimension(name)
    assert not plan.review_blockers
    formula, _, boundary, other = plan.claims
    assert boundary.statement.statement_type == "boundary"
    assert boundary.ref == formula.ref and formula.destination == "pending_metrics"
    assert other.ref and CODE in str(plan.docs)
    assert _restricted(name, plan.restricted_identifiers)
    assert _restricted("tbl_a." + name, plan.restricted_identifiers)
    assert not _restricted(CODE, plan.restricted_identifiers)


@pytest.mark.parametrize("options", [dict(scope="场景乙"), dict(dropped=[5]), dict(dropped=[7])])
def test_dimension_requires_verified_scope_and_header(options):
    assert_unsupported(dimension(joint=False, **options))


def test_conflicting_dimension_row_blocks_attachment():
    assert_unsupported(dimension(joint=False, tail="\n| dim_a | ❌ | 字段推断 | — |"))


def test_second_metric_in_same_section_prevents_attachment():
    row = "| dim_a | ✅ | 字段推断 | — |"

    def compete(peers, lines):
        lines.append("SUM(col_a)")
        peers.append(claim("formula", lines[-1], len(lines), target="指标乙"))

    plan = build(
        extra=row,
        raw=f"## 维度可拆解性\n{HEADER}\n{row}",
        kind="boundary",
        scope="维度可拆解性",
        object="dim_a",
        alter=compete,
    )
    assert plan.claims[2].blocker_code and not plan.claims[2].ref


def test_title_and_metadata_do_not_own_capability():
    plan = dimension(definitions=True)
    assert not plan.review_blockers and plan.claims[2].ref == plan.claims[0].ref
    assert CODE in str(plan.docs)


def test_business_rule_and_metric_settle_together_with_inferred_code_token():
    row = "| dim | ✅ | 字段推断 | — |"
    text = "场景甲编号为 SYS-API-DIM-FEE-001。"

    def add_rule(peers, lines):
        lines.append(text)
        peers.append(claim("definition", text, len(lines), target="场景甲", object="场景甲"))

    plan = build(
        extra=row,
        raw=f"## 维度可拆解性\n{HEADER}\n{row}",
        kind="boundary",
        scope="维度可拆解性",
        object="dim",
        alter=add_rule,
    )
    assert not plan.review_blockers and text in str(plan.docs)
    assert plan.claims[2].ref == plan.claims[0].ref and plan.claims[3].destination == "rule"


def test_pinned_name_still_blocks_public_code_in_joint_plan():
    plan = dimension(name="dim", extra_columns=["dim"])
    assert plan.claims[-1].blocker_code and CODE not in str(plan.docs)


def test_confirmed_column_dominates_inference():
    assert _restricted(CODE, {"dim"})
    assert not _restricted(CODE, {InferredDimension("dim")})
    assert _restricted(CODE + " dim", {InferredDimension("dim")})
    assert _restricted("tbl_a." + CODE, {InferredDimension("dim")})


def test_negated_branch_requires_more_than_a_complement():
    sql = SQL.replace(TEST, "NOT " + TEST)
    when = WHEN.replace(TEST, "NOT " + TEST)
    plan = build(sql=sql, conditions=[when], exceptions=[TEST, "ELSE 0"])
    assert plan.claims[0].destination == "pending_metrics"
    incomplete = build(sql=sql, conditions=["NOT " + TEST], exceptions=[TEST])
    assert incomplete.claims[0].blocker_code == "PUBLIC_TEXT_UNSAFE"


FALLBACK = "col_a 不在指定集合内或为 NULL 时，未进入 CASE 的 THEN 分支，该行以 0 计入 SUM"
WHEN = f"WHEN {TEST} THEN col_b ELSE 0"


@pytest.mark.parametrize(
    "condition,exception", [(TEST, FALLBACK), (WHEN, "ELSE 0"), (WHEN, FALLBACK)]
)
def test_complete_case_proof_keeps_annotations_private(condition, exception):
    plan = build(sql=SQL, conditions=[condition], exceptions=[exception])
    assert plan.claims[0].destination == "pending_metrics" and plan.docs
    assert "物理粒度证明" in plan.assets[plan.claims[0].ref].payload["pending_reason"]
    assert "col_a" not in str(plan.docs)


@pytest.mark.parametrize(
    "condition,exception",
    [
        (TEST, FALLBACK.replace("0", "1")),
        (TEST, FALLBACK.replace("或为 NULL", "")),
        (TEST, FALLBACK.replace("col_a", "col_b")),
        (TEST, FALLBACK + "，另限场景甲"),
        (TEST, FALLBACK.replace("SUM", "AVG")),
        (WHEN + " ELSE 0", FALLBACK),
        (WHEN.replace("ELSE 0", "ELSE 1"), FALLBACK),
        (WHEN.replace("col_b", "col_a"), FALLBACK),
        (WHEN.replace(" IN", " NOT IN"), FALLBACK),
        (WHEN.replace("V1", "V3"), FALLBACK),
    ],
)
def test_changed_case_annotation_is_unsafe(condition, exception):
    plan = build(sql=SQL, conditions=[condition], exceptions=[exception])
    assert plan.claims[0].blocker_code == "PUBLIC_TEXT_UNSAFE" and not plan.docs


@pytest.mark.parametrize("suffix", ["", "时不计入 col_b", "的记录不按 col_b 计入"])
@pytest.mark.parametrize("proof", ["missing", "else", "null", "prose"])
def test_inverse_needs_independent_unknown_coverage(suffix, proof):
    condition = WHEN if proof == "else" else TEST
    exceptions = [TEST + suffix]
    if proof == "null":
        exceptions.append(TEST + " OR col_a IS NULL")
    if proof == "prose":
        exceptions.append(FALLBACK.replace("不在", "在"))
    plan = build(
        sql=SQL.replace(TEST, "NOT " + TEST),
        conditions=[condition.replace(TEST, "NOT " + TEST)],
        exceptions=exceptions,
        grain=True,
    )
    formula = plan.claims[0]
    if proof == "missing":
        assert formula.destination == "review_blocker" and not formula.ref
        assert formula.blocker_code == "PUBLIC_TEXT_UNSAFE" and not plan.docs
    else:
        assert formula.destination == "metric" and formula.ref


@pytest.mark.parametrize(
    "before,marker,after",
    [
        ("", "", "上述规则已废止。"),
        ("仅限场景甲。", "", ""),
        ("以下为不适用的规则：", "- ", ""),
        ("- 仅限场景甲。", "- ", ""),
        ("", "- ", "- 以上规则不适用。"),
        ("- 说明甲。", "- ", "上述规则已废止。"),
    ],
)
@pytest.mark.parametrize("use", [USE, USE.replace("`", "")])
def test_authenticated_line_cannot_discard_context(before, marker, after, use):
    text = marker + use
    raw = "\n".join(filter(None, [before, text, after]))
    peer = claim("boundary", text, 1, raw=raw)
    number = 2 if before else 1
    merged(peer).rules[0].update(
        quote=text, source_evidence_refs=[{"lines": [number, number]}], source_evidence_spans=[text]
    )
    assert_unsupported(settle([raw], [peer], catalog=catalog()))


@pytest.mark.parametrize("complete", [False, True])
def test_serialized_merged_link_requires_row_proof(complete):
    text = "- " + USE
    raw = "- 说明甲。\n" + text
    peer = claim("boundary", text, 1, raw=raw)
    source = merged(peer)
    link = source.rules[0]
    assert set(link) == {"fingerprint", "physical_evidence", "status"}
    if complete:
        link.update(
            quote=text, source_evidence_refs=[{"lines": [2, 2]}], source_evidence_spans=[text]
        )
    source.rules = json.loads(json.dumps(source.rules, ensure_ascii=False))
    plan = settle([raw], [peer], catalog=catalog())
    if complete:
        assert "使用 标签甲 时需核验" in description(plan)
    else:
        assert_unsupported(plan)


@pytest.mark.parametrize(
    "prefix,separator",
    [
        (["# 总览", "## 场景甲"], "## 场景乙"),
        (["# 总览", "## 场景甲", "### 子项甲"], "### 子项乙"),
        ([], ""),
    ],
)
def test_term_requires_authenticated_header_and_compatible_ancestry(prefix, separator):
    row = f"| 指标甲 | {QUALIFIED} |"
    lines = [*prefix, "| 术语 | 含义 |", "|---|---|"] if prefix else []
    owner = claim("definition", row, len(lines) + 1)
    merged(owner)
    peer = claim("boundary", USE, len(lines) + 3)
    plan = settle([*lines, row, separator, USE], [owner, peer], catalog=catalog(ambiguous=True))
    assert_unsupported(plan)
    if not prefix:
        assert_unsupported(plan, 0)


def test_term_owner_can_support_a_child_of_the_same_section():
    row = f"| 指标甲 | {QUALIFIED} |"
    owner = claim("definition", row, 5)
    merged(owner)
    peer = claim("boundary", USE, 7)
    plan = settle(
        ["# 总览", "## 场景甲", "| 术语 | 含义 |", "|---|---|", row, "### 子项甲", USE],
        [owner, peer],
        catalog=catalog(ambiguous=True),
    )
    assert peer.destination == "rule" and "标签甲" in str(plan.docs)
    assert not peer.mapping_refs and "col_a" not in str(plan.docs)


@pytest.mark.parametrize(
    "initial,evidence",
    [
        ([InferredDimension("dim")], ["dim"]),
        (["dim"], [InferredDimension("dim")]),
        ([InferredDimension("dim"), "dim"], []),
        ([], [InferredDimension("dim"), "dim"]),
    ],
)
def test_confirmed_process_restriction_wins_in_any_order(initial, evidence):
    text = f"核对场景甲编号 {CODE}。"
    peer = narrative("process", text, 1, target="场景甲")
    plan = NativePlan(
        {},
        [peer],
        True,
        restricted_identifiers=initial,
        evidence_identifiers=evidence,
        document_texts={PAIR: text},
    )
    plan.build()
    assert peer.blocker_code and CODE not in str(plan.docs)


@pytest.mark.parametrize("word", ["Owner", "Agent", "Reviewer"])
def test_ordinary_word_is_not_a_second_column(word):
    text = f"使用 `col_a` 前请联系 {word} 确认。"
    plan = settle([text], [claim("boundary", text, 1)], catalog=catalog(second=word.lower()))
    assert description(plan) == text.replace("`col_a`", "标签甲")
    assert "标签乙" not in str(plan.docs)


@pytest.mark.parametrize("token", ["col_a", "dim_a", "tbl_a.owner", "owner 字段", "`owner`"])
def test_physical_tokens_are_never_disclosed_as_ordinary_words(token):
    text = f"使用 `col_a` 前请核验 {token}。"
    plan = settle([text], [claim("boundary", text, 1)], catalog=catalog(second="owner"))
    if token in {"tbl_a.owner", "dim_a"}:
        assert_unsupported(plan)
    else:
        assert "标签甲" in description(plan)
        if "owner" in token:
            assert "标签乙" in description(plan)
    assert all(name not in str(plan.docs) for name in ("col_a", "dim_a", "owner"))


@pytest.mark.parametrize(
    "raw,dropped,tail",
    [
        (f"```\n{ROW}\n```", [], "：" + NOTE),
        (f"{HEADER}\n|---|---|---|---|\n{ROW}", [4], "：" + NOTE),
        (f"{HEADER}\n|---|---|---|---|\n{ROW}", [5], "：" + NOTE),
        (f"{HEADER}\n{ROW}", [], "：" + NOTE),
        (f"| 名称 | 说明 | 来源 | 限制 |\n|---|---|---|---|\n{ROW}", [], "：" + NOTE),
        (ROW, [], "可按 col_a 分组"),
        (ROW, [], NOTE),
    ],
)
def test_explanation_requires_eligible_structure_and_separator(raw, dropped, tail):
    assert_unsupported(build(extra=ROW + tail, raw=raw, dropped=dropped))


@pytest.mark.parametrize("separator", [":", "：", "；", ";", "\n"])
def test_explanation_with_complete_table(separator):
    plan = build(extra=ROW + separator + NOTE, raw=f"{HEADER}\n|---|---|---|---|\n{ROW}")
    assert description(plan) == NOTE.replace("col_a", "属性甲").replace("GROUP BY", "分组子句")


@pytest.mark.parametrize("inferred", [False, True])
def test_exact_code_business_rule_retains_expression_gate(inferred):
    text = f"场景甲编号为 {CODE}。"
    peer = claim("definition", text, 1, target="场景甲", object="场景甲")
    plan = NativePlan(
        {},
        [peer],
        True,
        document_texts={PAIR: text},
        restricted_identifiers=[InferredDimension("dim")] if inferred else [],
    )
    plan.build()
    assert peer.blocker_code and CODE not in str(plan.docs)


def test_fabricated_mapping_still_blocked():
    candidate, errors = mapping(
        [f"| 指标甲 | 说明甲，对应 `{QUALIFIED}` |"], proposed_column="col_b"
    )
    assert errors[0]["code"] == "FABRICATED_MAPPING_BLOCKED"
    assert candidate["physical_mapping_blocked"]
    assert "proposed_column" not in candidate and "proposed_table_ref" not in candidate


def test_preceding_governing_lead_in_before_bullet_span_blocks_isolation():
    bullet = f"- {USE}"
    raw = f"{bullet}\n- 说明甲。"
    for lead_in, allowed in (("以下为不适用的规则：", False), ("## 规则说明", True)):
        peer = claim("boundary", bullet, 2, raw=raw)
        source = merged(peer)
        source.rules[0].update(
            source_evidence_refs=[{"lines": [2, 2]}],
            source_evidence_spans=[bullet],
            quote=bullet,
        )
        plan = settle([lead_in, bullet, "- 说明甲。"], [peer], catalog=catalog())
        if allowed:
            assert peer.destination == "rule" and "标签甲" in description(plan)
        else:
            assert_unsupported(plan)
