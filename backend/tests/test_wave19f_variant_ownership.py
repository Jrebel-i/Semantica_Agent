"""Frozen ownership, aggregate corroboration and filter coverage."""

from copy import deepcopy

import pytest
from test_verified_variant_evidence import verified

from semantica_agent.modules.distillation import sql_variant_plan as plan
from semantica_agent.modules.distillation.evidence_identity import evidence_fingerprint
from semantica_agent.modules.distillation.topic_evidence import SourceSpan

TARGET = "指标甲"
SCOPE = "变体分类"
TITLE = f"{SCOPE}：{TARGET}"
FORMULA = "SUM(col_a)"
METHOD = "- 类型: `sum`"
SHORT = "- 聚合: `SUM(...)`"
ROOT = f"# {TITLE}\n## 公式\n{FORMULA}"


def claim(kind, assertion, line, scope=SCOPE, *, target=TARGET, **kwargs):
    return verified(
        kind, assertion, line, target=target, object=target, applicable_scope=scope,
        business_domain=kwargs.pop("business_domain", "域甲"), unit="不适用", **kwargs,
    )


def variants(text, *claims, **kwargs):
    lines = {
        n: SourceSpan(doc_id="a", version_id="v1", start_line=n, end_line=n)
        for n in range(1, len(text.splitlines()) + 1)
    }
    return plan.document_variants(list(claims), text, lines, {}, **kwargs)[0]


def metadata(assertion, *sources, scope=TITLE, first=5, **kwargs):
    rows = []
    for source in sources:
        peer = claim("definition", assertion, first, scope, raw=source, **kwargs)
        rows.extend(peer.sources)
        first += len(source.splitlines())
    peer.sources = rows
    return peer


@pytest.mark.parametrize("scope", [TITLE, "聚合方式"])
def test_short_scope_and_frozen_section_own_the_same_claim(scope):
    owner = claim("formula", FORMULA, 3)
    body = f"{METHOD}\n{SHORT}"
    peer = metadata(body, body, scope=scope)
    (candidate,) = variants(f"{ROOT}\n## 聚合方式\n{body}", owner, peer)
    assert candidate.metadata == [peer]
    assert (owner.statement.applicable_scope, peer.statement.applicable_scope) == (SCOPE, scope)


@pytest.mark.parametrize("assertion,sources", [
    (SHORT, [METHOD, SHORT]), (METHOD, [SHORT, METHOD]),
    ("聚合方式：类型: `sum`", ["聚合方式：类型: `sum`；聚合: `SUM(...)`"]),
    (SHORT, [SHORT, METHOD, SHORT]),
])
def test_consolidated_claim_preserves_representative_and_every_anchor(assertion, sources):
    peer = metadata(assertion, *sources, scope=SCOPE)
    original = deepcopy([(row.anchor, row.fingerprint) for row in peer.sources])
    text = "\n".join([ROOT, "## 聚合方式", *sources])
    (candidate,) = variants(text, claim("formula", FORMULA, 3), peer)
    assert candidate.metadata == [peer]
    assert peer.statement.assertion == assertion
    assert [(row.anchor, row.fingerprint) for row in peer.sources] == original
    assert plan.aggregate_shorthand(peer.statement, sources, require_sources=True) == "SUM"


def test_removing_shorthand_anchor_leaves_insufficient_method_only_evidence():
    peer = metadata(SHORT, METHOD, SHORT, scope=SCOPE)
    peer.sources.pop()
    text = f"{ROOT}\n## 聚合方式\n{METHOD}"
    assert plan.aggregate_shorthand(peer.statement, [METHOD], require_sources=True) is None
    (candidate,) = variants(text, claim("formula", FORMULA, 3), peer)
    assert peer not in candidate.claims


@pytest.mark.parametrize("ellipsis", [SHORT, SHORT.replace("...", "…")])
@pytest.mark.parametrize("formula", ["SUM( col_a )", FORMULA, "SUM(col_b)", "SUM(DISTINCT col_a)"])
def test_mixed_sources_preserve_the_concrete_operand(ellipsis, formula):
    concrete = f"- 聚合: `{FORMULA}`"
    for assertion, sources in [(ellipsis, [METHOD, concrete, ellipsis]),
                               (concrete, [ellipsis, METHOD, concrete]), (METHOD, [concrete])]:
        peer = metadata(assertion, *sources)
        text = "\n".join([ROOT.replace(FORMULA, formula), "## 聚合方式", *sources])
        (candidate,) = variants(text, claim("formula", formula, 3), peer)
        assert (peer in candidate.metadata) == (formula in (FORMULA, "SUM( col_a )"))


@pytest.mark.parametrize("title", [
    SCOPE, TITLE, f"{SCOPE}: {TARGET}", f"{SCOPE}:{TARGET}", f"{SCOPE} - {TARGET}",
    f"{SCOPE}（{TARGET}）", f"{SCOPE}({TARGET})", f"  {SCOPE}:  {TARGET}  ",
])
def test_exact_title_compositions(title):
    assert plan.structural_scope_matches(SCOPE, title, TARGET)


@pytest.mark.parametrize("scope,title,target", [
    ("", "", TARGET), (TITLE, TITLE, ""),
    (SCOPE, TITLE + "乙", TARGET), (SCOPE, TITLE, "指标乙"), (SCOPE, TITLE, ""),
    ("", f"：{TARGET}", TARGET), (SCOPE, f"{SCOPE}{TARGET}", TARGET),
    ("全部", f"全部：{TARGET}", TARGET), ("不适用", f"不适用：{TARGET}", TARGET),
    (SCOPE, f"{SCOPE} ({TARGET})甲", TARGET), (SCOPE, f"{SCOPE} - {TARGET} - 乙", TARGET),
])
def test_title_requires_whole_segments(scope, title, target):
    assert not plan.structural_scope_matches(scope, title, target)


@pytest.mark.parametrize("barrier", [f"# {TITLE}", "# 指标乙", "## 分类乙", "## 公式（仅甲）"])
def test_nested_scope_or_second_root_blocks_ownership(barrier):
    text = f"{ROOT}\n{barrier}\n### 聚合方式\n{SHORT}"
    peer = metadata(SHORT, SHORT, first=6)
    (candidate,) = variants(text, claim("formula", FORMULA, 3), peer)
    assert peer not in candidate.claims


@pytest.mark.parametrize("damage", [
    "target", "business_domain", "effective_from", "version_id", "project_id", "doc_id",
    "stale", "missing", "pending", "dropped", "excluded", "duplicate", "competing", "frozen",
])
def test_ownership_requires_every_original_occurrence(damage):
    text = f"{ROOT}\n## 聚合方式\n{METHOD}\n{SHORT}"
    owner = claim("formula", FORMULA, 3)
    fields = {"target": "指标乙", "business_domain": "域乙", "effective_from": "2030-01-01"}
    peer = metadata(SHORT, METHOD, SHORT, **({damage: fields[damage]} if damage in fields else {}))
    claims = [owner, peer]
    options = {}
    row = peer.sources[0]
    if damage in ("version_id", "project_id", "doc_id"):
        row.anchor[damage] = "b"
        row.fingerprint = evidence_fingerprint(row.anchor, METHOD)
    elif damage == "stale":
        text = text.replace(METHOD, "- 类型: `SUM`")
    elif damage == "missing":
        row.fingerprint = None
    elif damage == "pending":
        row.rules[0]["status"] = "PENDING"
    elif damage == "dropped":
        options["dropped_lines"] = {3}
    elif damage == "excluded":
        options["excluded_spans"] = {TARGET: {("a", "v1", 5, 5)}}
    elif damage == "duplicate":
        text += f"\n# {TITLE}"
    elif damage == "competing":
        text += "\nSUM(col_b)"
        claims.append(claim("formula", "SUM(col_b)", 7))
    elif damage == "frozen":
        options["frozen_formula_targets"] = [TARGET, "指标乙"]
    candidates = variants(text, *claims, **options)
    assert candidates and all(peer not in c.claims for c in candidates)


@pytest.mark.parametrize("title", [TITLE + "乙", f"{SCOPE}: {TARGET}乙", f"{SCOPE} - {TARGET}乙",
                                   f"{SCOPE}（{TARGET}乙）", f"{SCOPE}({TARGET}乙)"])
def test_equal_qualified_scope_rejects_longer_target(title):
    peer = metadata(SHORT, SHORT, scope=title)
    text = f"{ROOT.replace(TITLE, title)}\n## 聚合方式\n{SHORT}"
    (candidate,) = variants(text, claim("formula", FORMULA, 3, title), peer)
    assert peer not in candidate.claims


@pytest.mark.parametrize("damage", ["duplicate", "other", "competing", "stale", "root", "ancestor"])
def test_equal_scopes_require_original_unique_aggregate_owner(damage):
    owner = claim("formula", FORMULA, 3)
    peer = metadata(SHORT, SHORT, first=6, scope=SCOPE)
    barrier = "# 指标乙" if damage == "other" else "## 聚合方式"
    text = f"{ROOT}\n{barrier}\n### 元数据\n{SHORT}"
    claims = [owner, peer]
    options = {}
    if damage == "duplicate":
        text += f"\n# {TITLE}"
    elif damage == "competing":
        text += "\nAVG(col_b)"
        claims.append(claim("formula", "AVG(col_b)", 7))
    elif damage == "stale":
        # Legacy formula candidates survive extraction even with a stale frozen span.
        owner.sources[0].rules[0].pop("physical_evidence")
        text = text.replace(FORMULA, "SUM(col_b)")
    elif damage == "root":
        options["dropped_lines"] = {1}
    elif damage == "ancestor":
        options["excluded_spans"] = {TARGET: {("a", "v1", 4, 4)}}
    candidates = variants(text, *claims, **options)
    assert candidates and all(peer not in c.claims for c in candidates)


@pytest.mark.parametrize("line", [1, 2, 4, 5])
def test_blocked_mandatory_predicate_or_governing_heading_breaks_coverage(line):
    row = "| col_b = 'a' | 必须 |"
    peer = claim("filter", row, 5)
    text = f"{ROOT}\n## WHERE 过滤条件\n{row}"
    (candidate,) = variants(
        text, claim("formula", FORMULA, 3), peer, dropped_lines={1} if line == 1 else set(),
        excluded_spans={} if line == 1 else {TARGET: {("a", "v1", line, line)}},
    )
    assert candidate.filter_mismatch
    assert peer not in candidate.peers


@pytest.mark.parametrize("explicit", [True, False])
def test_table_declaration_accepts_resolved_alias(explicit):
    alias = "别名甲"
    owner = claim("formula", FORMULA, 3, **({} if explicit else {"display_label": alias}))
    row = "- `db.tbl_a`"
    peer = claim("definition", row, 5, "涉及表", target=alias)
    text = f"{ROOT}\n## 涉及表\n{row}"
    aliases = {id(owner): {alias}} if explicit else {}
    (candidate,) = variants(text, owner, peer, owner_aliases=aliases)
    assert candidate.evidence.source_tables == ["db.tbl_a"]
    assert peer in candidate.peers


@pytest.mark.parametrize("method", ["SUM", "AVG", "MIN", "MAX", "COUNT"])
@pytest.mark.parametrize(
    "template", ["类型: `{}`", "## 聚合方式\n- 类型: `{}`", "聚合方式：类型: `{}`"]
)
def test_bounded_declarations_and_concrete_arguments(method, template):
    declaration = template.format(method.lower())
    expression = f"{method}(col_a)"
    display = f"- 聚合: `{expression}`"
    peer = metadata(declaration, declaration, display)
    text = f"{ROOT.replace(FORMULA, expression)}\n## 聚合方式\n{declaration}\n{display}"
    (candidate,) = variants(text, claim("formula", expression, 3), peer)
    assert candidate.metadata == [peer]
    assert not variants(text, peer)


@pytest.mark.parametrize("bad", [
    "- 类型: `avg`", "- 类型: `sum` 仅甲", "- 类型: `sum(col_a)`", "- 类型: `distinct sum`",
    "- 聚合: `SUM(DISTINCT col_a)`", "- 聚合: `SUM(col_a, col_b)`", "- 聚合: `AVG(...)`",
    "- 聚合: `SUM(col_a)` 仅甲", "## 分类乙\n- 类型: `sum`", "类型: avg；聚合: SUM(...)",
    "- 聚合: `SUM(col_b)`", "- 聚合: `SUM(col_a + col_b)`", "- 类型: `sum", "甲",
    "- 聚合: `SUM(DISTINCT)`", "##聚合方式\n- 类型: `sum`",
])
def test_one_conflict_cannot_hide_behind_a_method_only_representative(bad):
    peer = metadata(METHOD, METHOD, bad)
    text = f"{ROOT}\n## 聚合方式\n{METHOD}\n{bad}"
    (candidate,) = variants(text, claim("formula", FORMULA, 3), peer)
    assert peer not in candidate.claims


@pytest.mark.parametrize("sources", [[], [None], [METHOD, None], [SHORT, ""],
                                     [SHORT, "- 聚合: `SUM(col_a)`", "- 聚合: `SUM(col_b)`"]])
def test_missing_or_inconsistent_facts_never_verify(sources):
    rule = metadata(SHORT, SHORT).statement
    assert plan.aggregate_shorthand(rule, sources, require_sources=True) is None


@pytest.mark.parametrize("formula", ["SUM(col_b)", "SUM(DISTINCT col_a)", "AVG(col_a)"])
def test_representative_cannot_change_the_formula_operand_or_method(formula):
    display = "- 聚合: `SUM(col_a)`"
    text = f"{ROOT.replace(FORMULA, formula)}\n## 聚合方式\n{METHOD}\n{display}"
    peer = metadata(METHOD, METHOD, display)
    candidates = variants(text, claim("formula", formula, 3), peer)
    assert candidates and all(peer not in candidate.claims for candidate in candidates)


def test_ellipsis_cannot_hide_distinct_in_the_owner():
    formula = "COUNT(DISTINCT col_a)"
    display = "- 聚合: `COUNT(...)`"
    text = f"{ROOT.replace(FORMULA, formula)}\n## 聚合方式\n{display}"
    peer = metadata(display, display)
    (candidate,) = variants(text, claim("formula", formula, 3), peer)
    assert peer not in candidate.claims


@pytest.mark.parametrize(
    "source", [f"聚合方式\n{METHOD}\n{SHORT}", f"## 聚合方式\n{METHOD}\n{SHORT}"]
)
def test_multiline_metadata_can_include_its_structural_heading(source):
    peer = metadata(SHORT, source, first=4)
    (candidate,) = variants(f"{ROOT}\n{source}", claim("formula", FORMULA, 3), peer)
    assert candidate.metadata == [peer]


ROWS = [
    ("col_b = 'a'", "值仅示例"), ("col_c = 'b'", "值仅示例"),
    ("col_d = 'c'", "不固定"), ("col_e >= 3", "必须"),
]


@pytest.mark.parametrize("damage", [None, "missing", "role", "threshold", "sibling", "period"])
def test_filter_coverage_requires_each_predicate_role_and_owner(damage):
    text = f"{ROOT}\n## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|"
    period = {"effective_from": "2024-01-01", "effective_to": "2024-12-31"}
    claims = [claim("formula", FORMULA, 3, **period)]
    for n, (predicate, role) in enumerate(ROWS, 7):
        row = f"| {predicate} | {role} |"
        text += f"\n{row}"
        if n == 7 and damage == "missing":
            continue
        target = "指标乙" if n == 10 and damage == "sibling" else TARGET
        if n == 9 and damage == "role":
            role = "必须"
        if n == 10 and damage == "threshold":
            predicate = "col_e >= 4"
        if n == 10 and damage == "period":
            period = {"effective_from": "2025-01-01"}
        claims.append(claim("filter", row, n, "WHERE 过滤条件", target=target,
                            conditions=[predicate, role], **period))
    (candidate,) = variants(text, *claims, all_targets=[TARGET, "指标乙"])
    assert candidate.filter_mismatch == bool(damage)
    if not damage:
        assert [f.kind for f in candidate.filter_facts] == [
            "example", "example", "exploratory", "required",
        ]
        assert candidate.evidence.required_filters == ["col_e >= 3"]
        assert candidate.filter_facts[-1].spans == tuple(claims[-1].spans())


@pytest.mark.parametrize("damage", [None, "multiple", "dropped", "excluded"])
def test_alias_needs_one_eligible_formula(damage):
    alias = "别名甲"
    owner = claim("formula", FORMULA, 3, display_label=alias)
    row = "| col_b = 'a' | 必须 |"
    text = f"{ROOT}\n## WHERE 过滤条件\n{row}"
    peer = claim("filter", row, 5, "WHERE 过滤条件", target=alias)
    claims = [owner, peer]
    if damage == "multiple":
        text += "\nSUM(col_b)"
        claims.append(claim("formula", "SUM(col_b)", 6, target="指标乙", display_label=alias))
    candidates = variants(
        text, *claims, dropped_lines={3} if damage == "dropped" else set(),
        excluded_spans={TARGET: {("a", "v1", 3, 3)}} if damage == "excluded" else {},
    )
    assert candidates and sum(peer in c.peers for c in candidates) == (1 if not damage else 0)


@pytest.mark.parametrize("scope", ["全部", "不适用"])
def test_preamble_aggregate_before_unrelated_h1_attaches(scope):
    text = f"{FORMULA}\n{SHORT}\n# 其他说明\n甲项"
    owner = claim("formula", FORMULA, 1, scope=scope)
    peer = metadata(SHORT, SHORT, scope=scope, first=2)
    (candidate,) = variants(text, owner, peer)
    assert candidate.metadata == [peer]


def test_exact_scope_equality_rejects_different_qualified_target():
    other = f"{SCOPE}：指标乙"
    assert not plan.structural_scope_matches(other, other, TARGET)
    text = f"# {other}\n## 公式\n{FORMULA}\n## 聚合方式\n{SHORT}"
    owner = claim("formula", FORMULA, 3, scope=other)
    peer = metadata(SHORT, SHORT, scope=other, first=5)
    (candidate,) = variants(text, owner, peer)
    assert peer not in candidate.claims
