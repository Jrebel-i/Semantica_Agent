"""Wave 26-D regression coverage using synthetic frozen spans."""

import pytest
from test_wave19g_native_projection import SQL, TEST, build, claim
from test_wave22f_native_settlement import assert_unsupported, settle
from test_wave24d_native_unlock import FRONT, PATH, assert_emitted

from semantica_agent.modules.distillation.field_label_evidence import verified_declaration_lines
from semantica_agent.modules.distillation.native_plan import (
    _complete_fallback,
    _formula_branch,
    _public_formula_annotations,
)
from semantica_agent.modules.semantics.native import validate_tree

DEPENDENCY = "- 依赖字段: `col_a`"


@pytest.mark.parametrize("prefix", [[], ["## 时间语义"], ["## 甲项", "甲项说明"]])
@pytest.mark.parametrize("side", ["", "before", "after"])
def test_dependency_span_and_section_conflicts(prefix, side):
    lines = [*prefix, DEPENDENCY]
    raw = "\n".join(lines)
    other = "- 依赖列: `col_b`"
    start = 1
    if side == "before":
        lines.insert(0, other)
        start = 2
    elif side:
        lines.append(other)
    peer = claim("definition", raw, start)
    spans = list(verified_declaration_lines(peer, lines, {}))
    assert spans == ([] if side else [tuple(range(1, len(lines) + 1))])


@pytest.mark.parametrize("marker,fence", [("-", ""), ("*", ""), ("-", "```"), ("-", "~~~")])
def test_flattened_temporal_declaration_requires_exact_bullet_outside_fence(marker, fence):
    raw = f"## 时间语义\n{marker} {DEPENDENCY[2:]}"
    lines = raw.splitlines()
    if fence:
        lines = [fence, *lines, fence]
    peer = claim("definition", "时间语义的" + DEPENDENCY[2:], 2 if fence else 1, raw=raw)
    spans = list(verified_declaration_lines(peer, lines, {}))
    assert spans == ([(1, 2)] if marker == "-" and not fence else [])


def test_single_dependency_projects_without_crashing():
    plan = build(extra=DEPENDENCY)
    assert_emitted(plan, "pending_metrics", {"col_a", "col_b"})
    assert plan.claims[-1].ref == plan.claims[0].ref


DEFINITION = f"通过 `{PATH}` 引用甲项和乙项。"
CHECK = "读取时必须核验状态"
EXCLUDE = "不得将丙项视为已确认项"
LIMIT = f"{CHECK}；{EXCLUDE}。"


def joint(*, kind="exception", raw=DEFINITION + LIMIT, text=LIMIT, count=2, front=FRONT,
          separate=False, invalid=False, duplicate=False, definition=DEFINITION, **changes):
    lines = [*front.splitlines(), raw]
    peers = [claim("definition", definition, 5, raw=raw)]
    if separate:
        lines.append(raw)
    fields = dict(conditions=[CHECK], exceptions=[EXCLUDE])
    for _ in range(count - 1):
        peer = claim(kind, text, len(lines), raw=raw, **(fields | changes))
        if duplicate:
            peer.sources *= 2
        if invalid:
            peer.sources[0].rules.clear()
        peers.append(peer)
    return settle(lines, peers)


@pytest.mark.parametrize("kind", ["exception", "boundary"])
@pytest.mark.parametrize("prefix,gap", [("", ""), ("- ", "  ")])
def test_joint_metadata_keeps_both_claims(kind, prefix, gap):
    plan = joint(kind=kind, raw=prefix + DEFINITION + gap + LIMIT)
    payload = assert_emitted(plan, "rule", {PATH})
    assert payload["description"] == DEFINITION.replace(f"`{PATH}`", "前文元数据项")
    peer = plan.claims[1]
    companion = plan.assets[peer.ref].payload
    assert companion["description"] == LIMIT and PATH not in str(plan.docs)
    assert companion["exceptions"] == peer.statement.exceptions
    assert companion["conditions"] == peer.statement.conditions


@pytest.mark.parametrize("options", [
    dict(count=1), dict(count=3), dict(separate=True), dict(invalid=True),
    dict(target="指标乙"), dict(business_domain="乙类"), dict(applicable_scope="乙项"),
    dict(effective_from="2025-01-01"), dict(effective_to="2025-02-01"),
    dict(text=EXCLUDE + "。"), dict(text=LIMIT.replace("丙", "丁")),
    dict(exceptions=[]), dict(exceptions=["丁项"]), dict(kind="boundary", conditions=[]),
    dict(duplicate=True), dict(exceptions=[CHECK]), dict(formula="SUM(col_x)"),
    dict(text=LIMIT + "禁止使用丁项。", raw=DEFINITION + LIMIT + "禁止使用丁项。"),
    dict(raw="禁止" + DEFINITION + LIMIT), dict(raw=DEFINITION + LIMIT + "另需核验。"),
    dict(front=FRONT.replace("requires", "other")), dict(conditions=[f"`{PATH}`"]),
    dict(raw=DEFINITION + LIMIT + f"`{PATH}`", text=LIMIT + f"`{PATH}`"),
])
def test_joint_metadata_requires_complete_verified_pair(options):
    plan = joint(**options)
    assert plan.claims[0].destination == "review_blocker" and not plan.claims[0].ref


@pytest.mark.parametrize("tail", [
    "不", "禁止", "并非", "若满足条件则", "不。", "若满足条件则；", "若满足条件。",
])
def test_joint_cannot_detach_outer_qualification(tail):
    first = DEFINITION + tail
    text = "允许甲项。"
    plan = joint(kind="boundary", definition=first, raw=first + text, text=text,
                 conditions=[text], exceptions=[])
    assert plan.claims[0].destination == "review_blocker"


@pytest.mark.parametrize("kind", ["boundary", "exception"])
@pytest.mark.parametrize("text,conditions,exceptions", [
    (LIMIT + "不计入丁项。", [CHECK], [EXCLUDE]),
    (CHECK + "；不允许合并丙项。", ["不允许合并丙项"], [CHECK]),
    (LIMIT + "需核验丁项。", [CHECK], [EXCLUDE]),
    (LIMIT, [LIMIT], []), (LIMIT, [LIMIT], [CHECK, EXCLUDE]),
    ("则允许甲项。", ["则允许甲项"], []),
])
def test_joint_requires_complete_structured_roles(kind, text, conditions, exceptions):
    plan = joint(kind=kind, raw=DEFINITION + text, text=text,
                 conditions=conditions, exceptions=exceptions)
    assert plan.claims[0].destination == "review_blocker"


@pytest.mark.parametrize("word", [
    "不得", "禁止", "不可", "不能", "不应", "不允许", "不计入", "不含", "不包括", "排除",
    "除外", "不视为", "无权", "严禁", "切勿", "不得将", "非",
])
def test_boundary_cannot_hide_restriction_in_conditions(word):
    text = f"{word}甲项。"
    plan = joint(kind="boundary", raw=DEFINITION + text, text=text,
                 conditions=[text], exceptions=[])
    assert plan.claims[0].destination == "review_blocker"


ELSE = "进入 CASE 的 ELSE 分支时，该记录的求和项为 0。"
LIST = "当 `col_a` 列表匹配条件未为真时，该行对指标甲求和的贡献值为 0。"


@pytest.mark.parametrize("grain", [True, False])
@pytest.mark.parametrize("note", [
    ELSE, LIST, "进入case的else分支时,该行贡献为0.",
    "col_a列表匹配条件为假或未知时，该记录的求和项为0",
    LIST.replace("指标甲", "甲项").replace("未为真", "未判定为真"),
    LIST.replace("指标甲", "属性甲").replace("未为真", "不为真"),
])
def test_pinned_sum_fallback_is_private(grain, note):
    fallback = "0" if grain else "-2.5"
    note = note.replace("0", fallback)
    plan = build(sql=SQL.replace("ELSE 0", f"ELSE {fallback}"), grain=grain,
                 conditions=[TEST], exceptions=[note])
    assert_emitted(plan, "metric" if grain else "pending_metrics", {"col_a", "col_b", "col_g"})
    assert plan.claims[0].statement.exceptions == [note] and note not in str(plan.docs)


def test_list_prose_without_fallback_is_not_a_branch_annotation():
    rule = claim("formula", "SUM(col_b)", 1, conditions=["需核验列表匹配条件"]).statement
    assert _public_formula_annotations(rule) == rule
    plan = build(sql="SUM(col_b)", conditions=["列表匹配条件未为真时，需人工审核。"])
    assert_emitted(plan, "pending_metrics", {"col_b"})


@pytest.mark.parametrize("note", [LIST, ELSE])
@pytest.mark.parametrize("field", ["conditions", "exceptions"])
def test_absent_formula_rejects_branch_prose_but_ignores_quoted_literals(note, field):
    for suffix in ("", " -- foo"):
        peer = claim("definition", "甲项定义", 1, **{field: [note + suffix]})
        assert _public_formula_annotations(peer.statement) is None
        plan = settle(["甲项定义"], [peer])
        assert not plan.docs and peer.blocker_code == "PUBLIC_TEXT_UNSAFE"
    for quote in ("'", '"'):
        item = f"col_a = {quote}{note}{quote}"
        rule = claim("formula", "SUM(col_b)", 1, **{field: [item]}).statement
        assert _public_formula_annotations(rule) is rule


@pytest.mark.parametrize("target", ["指标 甲", "ABC DEF"])
@pytest.mark.parametrize("owner", [None, "", "  ", "指标乙"])
def test_sum_owner_is_optional_or_exact(target, owner):
    note = LIST.replace("指标甲", f" {target} " if owner is None else owner)
    rule = claim("formula", SQL, 1, target=target, conditions=[note]).statement
    public = _public_formula_annotations(rule, pinned_pair=True)
    assert (public is not None) == (owner in (None, ""))


@pytest.mark.parametrize(
    "predicate", ["col_a = 'V1'", "col_a NOT IN ('V1')", "col_a > 1", "col_a IS NULL", TEST]
)
def test_else_branch_accepts_single_searched_when(predicate):
    plan = build(sql=SQL.replace(TEST, predicate), exceptions=[ELSE])
    assert_emitted(plan, "pending_metrics", {"col_a", "col_b"})


@pytest.mark.parametrize("note", [LIST, ELSE])
@pytest.mark.parametrize("predicate", [
    "col_a IN ()", "col_a IN UNNEST(ARRAY('V1'))", "col_a IN (SELECT col_a FROM tbl_a)",
])
def test_invalid_predicate_never_proves_branch(predicate, note):
    rule = claim("formula", SQL.replace(TEST, predicate), 1, exceptions=[note]).statement
    assert _public_formula_annotations(rule, admitted=True, pinned_pair=True) is None
    if predicate == "col_a IN ()":
        branch = _formula_branch(rule.formula)
        assert branch and not _complete_fallback(note, rule, branch, None, "SUM", pinned_pair=True)


@pytest.mark.parametrize("predicate", ["LOWER(col_a) IN ('V1')", TEST + " AND col_a = 'V1'"])
def test_list_match_rejects_non_direct_in_predicate(predicate):
    rule = claim("formula", SQL.replace(TEST, predicate), 1, exceptions=[LIST]).statement
    assert _public_formula_annotations(rule, admitted=True, pinned_pair=True) is None


def test_round2_b1_b2_b6_guards():
    # B1: conditional prefix like 仅当...； cannot detach from permission clause.
    raw = DEFINITION + "仅当甲项有效；允许甲项。"
    plan = joint(
        raw=raw,
        definition=DEFINITION + "仅当甲项有效；",
        text="允许甲项。",
        statement_type="boundary",
        conditions=["允许甲项"],
        exceptions=[],
    )
    assert not plan.docs
    # B2: exclusion clause 丁项不纳入统计 cannot hide solely inside conditions.
    for extra in ("丁项不纳入统计。", "丁项不参与计算。"):
        text = f"{CHECK}；{LIMIT}{extra}"
        plan = joint(
            raw=DEFINITION + text,
            text=text,
            conditions=[CHECK, extra.rstrip("。")],
            exceptions=[LIMIT.rstrip("。")],
        )
        assert not plan.docs
    # B6: ordinary prose with column-like token before list condition remains accepted.
    plan = build(sql="SUM(col_b)", conditions=["VIP 列表匹配条件未为真时，该记录需人工审核。"])
    assert_emitted(plan, "pending_metrics", {"col_b"})


@pytest.mark.parametrize("note", [LIST, ELSE])
@pytest.mark.parametrize("fallback", ["NULL", "'0'", "'V1'"])
def test_even_matching_non_numeric_fallback_is_unsafe(note, fallback):
    sql = SQL.replace("ELSE 0", f"ELSE {fallback}")
    rule = claim("formula", sql, 1, conditions=[note.replace("0", fallback)]).statement
    assert _public_formula_annotations(rule, pinned_pair=True) is None


@pytest.mark.parametrize("note", [ELSE, LIST, ELSE + " -- foo", LIST + " -- foo"])
@pytest.mark.parametrize("sql", [
    "AVG(col_b)", "SUM(col_z)", SQL.replace("SUM", "AVG"), SQL.replace("col_b", "col_z"),
    SQL.replace("col_a", "col_z"), SQL.replace("ELSE", "WHEN col_a = 'V3' THEN col_b ELSE"),
    SQL.replace("ELSE 0", "ELSE 1"), SQL.replace("ELSE 0", "ELSE '0'"),
])
def test_unproved_sum_branch_blocks(sql, note):
    if "col_z IN" in sql:
        note = note.replace("col_a", "col_z")
    plan = build(sql=sql, exceptions=[note])
    assert not plan.docs and plan.claims[0].blocker_code == "PUBLIC_TEXT_UNSAFE"


@pytest.mark.parametrize("sql,note", [
    (SQL.replace(" IN", " NOT IN"), LIST), (SQL.replace(TEST, "col_a = 'V1'"), LIST),
    (SQL, LIST.replace("col_a", "col_b")), (SQL, LIST.replace("指标甲", "指标乙")),
    (SQL.replace("col_a", "LOWER(col_a)"), LIST),
    (SQL, LIST.replace("`col_a`", "`col_a")), (SQL, LIST.replace("`col_a`", "col_a`")),
    (SQL, LIST.replace("0", "'0'")), (SQL, ELSE + "另需核验。"),
])
def test_exact_branch_semantics_required(sql, note):
    plan = build(sql=sql, conditions=[note])
    assert not plan.docs and plan.claims[0].blocker_code == "PUBLIC_TEXT_UNSAFE"


TAG = "`auto` — 自动解析自 ToolX SQL query"
WARNING = "- 表达式归一化可能丢失边界情况"


def test_source_description_is_public_prose():
    text = "指标甲来源：甲项和乙项。"
    plan = settle([text], [claim("definition", text, 1)])
    assert assert_emitted(plan, "rule", set())["description"] == text


@pytest.mark.parametrize("before,after", [
    ("```md", "```"), ("~~~", "~~~"), ("", "  但必须排除甲项。"),
])
def test_provenance_requires_complete_unfenced_item(before, after):
    raw = f"## 置信度\n- {TAG}"
    owner = claim("definition", "甲项定义", 1)
    peer = claim("definition", f"指标甲的置信度：{TAG}", 3, raw=raw)
    assert_unsupported(settle(["甲项定义", before, raw, after], [owner, peer]))


@pytest.mark.parametrize("heading,suffix", [
    ("置信度", "口径变体的"), ("来源", "指标变体"), ("推导来源", "的"),
])
def test_flattened_assignment_skips_only_metadata(heading, suffix):
    raw = f"## {heading}\n- {TAG}"
    owner = claim("definition", "甲项定义", 1)
    peer = claim("definition", f"指标甲{suffix}{heading}：{TAG}", 2, raw=raw, object=heading)
    warning = claim("boundary", WARNING, 4, applicable_scope=heading)
    plan = settle(["甲项定义", raw, WARNING], [owner, peer, warning])
    assert peer.destination == "skip" and not peer.ref and not plan.review_blockers
    assert warning.ref and WARNING[2:] in str(plan.docs) and "ToolX" not in str(plan.docs)
    assert not list(validate_tree(plan.docs, "warehouse"))


@pytest.mark.parametrize("owner_target,prefix", [("指标乙", "指标甲"), ("指标甲", "指标乙")])
def test_flattened_provenance_cannot_borrow_an_owner(owner_target, prefix):
    raw = f"## 置信度\n- {TAG}"
    owner = claim("definition", "甲项定义", 1, target=owner_target)
    peer = claim("definition", f"{prefix}口径变体的置信度：{TAG}", 2, raw=raw)
    plan = settle(["甲项定义", raw], [owner, peer])
    assert_unsupported(plan, independent_peer=0 if owner_target != peer.statement.target else None)


@pytest.mark.parametrize("raw,owner", [
    (f"## 置信度\n- {TAG}", False), (f"## 置信度\n- {TAG}；必须排除甲项", True),
    (f"## 来源\n- {TAG}", True), (f"## 置信度\n- {TAG.replace('auto', 'manual')}", True),
    (f"## 置信度\n- {TAG}\n{WARNING}", True), (f"- {TAG}", True),
])
def test_flattened_assignment_needs_exact_span_and_owner(raw, owner):
    peers = [claim("definition", "甲项定义", 1)] if owner else []
    peer = claim("definition", f"指标甲口径变体的置信度：{TAG}", 2, raw=raw)
    assert_unsupported(settle(["甲项定义", raw], [*peers, peer]))
