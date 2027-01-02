"""Wave 25-E. Frozen aggregate qualifications and component table evidence."""

from collections import defaultdict
from types import SimpleNamespace

import pytest
from test_semantic_wire_v3 import frozen_source
from test_wave20e_draft_and_composite import statement

from semantica_agent.modules.distillation import semantic_verify as verify
from semantica_agent.modules.distillation import synthesis_draft as draft
from semantica_agent.modules.distillation import verified_variant_evidence as replay

BASE = "指标甲 UNIT\n= SUM(col_a)"
SCOPE = "数据范围 = 运行时探针确认的有效分区/快照范围（仅 `eng_a` 的 EngineA）"
LOW = "col_t >= start_time"
HIGH = "col_t < end_time"


def extract(
    base=BASE,
    scope=SCOPE,
    *,
    conditions=None,
    filters=(LOW, HIGH),
    whole=False,
    kind="REQUIRED",
    tail="",
    external=False,
    prefix=False,
):
    block = base if prefix else f"{base}\n+ {scope}\n+ {LOW}\n+ {HIGH}"
    source = frozen_source(block + tail)
    last = 6 + len(block.splitlines())
    lines = [7, last]
    rule = dict(
        target="指标甲",
        business_domain="域甲",
        object="对象甲",
        applicable_scope="范围甲",
        assertion="指标甲",
        statement_type="formula",
        formula="SUM(col_a)",
        conditions=[scope] if conditions is None else conditions,
    )
    physical = dict(
        claim_index=0,
        formula=rule["formula"],
        evidence=dict(lines=lines),
        filters=[
            dict(kind=kind, expression=text, evidence=dict(lines=lines if whole else [i, i]))
            for i, text in enumerate(filters, last - 1)
        ],
    )
    if external:
        physical["filters"][0]["evidence"]["lines"] = [last + 1, source["anchor"]["end_line"]]
    answer = dict(
        claims=[dict(source_id=source["id"], lines=lines, rule=rule)], physical_evidence=[physical]
    )
    return verify.materialize_stage2_extract_v3("指标甲", [source], answer, validate_public=False)


@pytest.mark.parametrize("label", ["数据范围", "统计范围", "快照范围", "分区范围", "口径范围"])
def test_optional_header_and_explicit_scope(label):
    scope = f"{label} = 仅使用已确认的范围"
    assert extract("= SUM(col_a)", scope).physical_evidence[0].formula == "SUM(col_a)"
    assert verify._grounded_formula_expression("SUM(col_a)", f"{BASE}\n+ {scope}")


@pytest.mark.parametrize(
    "rhs",
    [
        "col_b",
        "100",
        "SUM(col_b)",
        "有效范围 SUM(col_b)",
        "有效范围 + col_b",
        "有效范围*100",
        "有效范围/col_b",
        "有效范围-100",
        "有效范围\n+ col_b",
        "有效范围\n+ 100",
        "有效范围\n+ SUM(col_b)",
        "有效范围\n+ col_b + 1 = 2",
    ],
)
def test_scope_never_absorbs_arithmetic(rhs):
    scope = f"数据范围 = {rhs}"
    with pytest.raises(ValueError, match="物理公式不符"):
        extract(scope=scope, conditions=scope.split("\n+ "))


@pytest.mark.parametrize(
    "changes",
    [
        dict(conditions=[]),
        dict(conditions=["数据范围"]),
        dict(filters=(LOW,)),
        dict(filters=("col_t > start_time", HIGH)),
        dict(filters=(LOW, "col_t <= end_time")),
        dict(filters=(HIGH, LOW)),
        dict(conditions=[SCOPE, LOW], filters=("col_b = 1", HIGH)),
        dict(base="指标甲\n= SUM(col_b)"),
        dict(base=BASE + " + col_b"),
    ],
)
def test_every_qualification_requires_exact_ownership(changes):
    with pytest.raises(ValueError, match="物理公式不符|筛选依据不符"):
        extract(**changes)


@pytest.mark.parametrize("tail", [f"\n+ {LOW}", "\n  + 10"])
@pytest.mark.parametrize("prefix", [False, True])
def test_formula_cannot_stop_before_continuation(tail, prefix):
    with pytest.raises(ValueError, match="物理公式不符"):
        extract(
            tail=tail,
            prefix=prefix,
            filters=() if prefix else (LOW, HIGH),
            conditions=[] if prefix else [SCOPE],
        )


@pytest.mark.parametrize("tail", [f"\nNOT (\n{LOW}\n)", f"\n/*\n{LOW}\n*/"])
def test_unrelated_passage_cannot_prove_block_filter(tail):
    with pytest.raises(ValueError, match="筛选依据不符"):
        extract(tail=tail, external=True)


def test_external_filter_needs_its_own_affirmative_evidence():
    extra = "col_b = 1"
    assert extract(
        tail=f"\nWHERE {extra}", external=True, conditions=[SCOPE, LOW], filters=(extra, HIGH)
    )


@pytest.mark.parametrize("kind", ["EXAMPLE", "EXPLORATORY", "EXPLANATORY"])
def test_optional_filters_cannot_retain_bounds(kind):
    with pytest.raises(ValueError, match="物理公式不符"):
        extract(kind=kind)


def test_conditions_must_preserve_exact_comparisons():
    with pytest.raises(ValueError, match="物理公式不符"):
        extract(conditions=[SCOPE, "col_t >= end_time"])
    assert extract(conditions=[SCOPE, LOW, HIGH, "条件甲"], filters=(), tail="\n条件甲")


PARTS = ("组件甲", "组件乙", "组件丙", "组件丁")
HEADER = "| 组件 | 场景ID | 组合角色 |"
ROW = "| [组件甲](../../path/组件甲.md) | ID-001 | 角色说明甲 |"
VISIBLE = "| 组件甲 | ID-001 | 角色说明甲 |"


def blocked(*, header=HEADER, delimiter="|---|---|---|", row=ROW, assertion=VISIBLE, fault=None):
    parent = statement("指标甲", formula="指标甲 = " + " + ".join(PARTS))
    lines = [parent.formula, header, delimiter]
    rules = [parent]
    for i, name in enumerate(PARTS, 1):
        raw = f"| [{name}](./{name}.md) | ID-{i:03} | 角色说明{name[-1]} |"
        lines.append(row if i == 1 else raw)
        visible = f"| {name} | ID-{i:03} | 角色说明{name[-1]} |"
        rules.append(statement(name, assertion=assertion if i == 1 else visible))
    if fault == "domain":
        rules[1] = rules[1].model_copy(update=dict(business_domain="域乙"))
    if fault == "time":
        rules[1] = rules[1].model_copy(update=dict(effective_from="2020-01-01"))
    sources = {}
    for i, rule in enumerate(rules):
        line = i + 3 if i else 1
        anchor = frozen_source(lines[line - 1], first=line)["anchor"]
        if i == 1 and fault == "document":
            anchor["doc_id"] = "d2"
        if i == 1 and fault == "version":
            anchor["version_id"] = "v2"
        if i == 1 and fault == "partial":
            anchor["start_offset"] = 0
            anchor["end_offset"] = len(row)
            lines[line - 1] += " 甲 |"
        fingerprint = draft.evidence_fingerprint(anchor, row if i == 1 else lines[line - 1])
        if i == 1 and fault == "unsigned":
            fingerprint = "invalid"
        sources[draft.semantic_fingerprint(rule)] = [
            SimpleNamespace(anchor=anchor, fingerprint=fingerprint)
        ]
    if fault == "missing":
        rules.pop()
    if fault == "duplicate":
        rival = rules[1].model_copy(update=dict(assertion=ROW))
        sources[draft.semantic_fingerprint(rival)] = sources[draft.semantic_fingerprint(rules[1])]
        rules.append(rival)
    return draft._formula_dependencies(
        rules,
        {"指标甲", *PARTS},
        {},
        route_sources=sources,
        document_lines=lambda _: lines,
        project_id="p",
    )


@pytest.mark.parametrize("title", ["组合角色", "组件角色", "业务角色", "角色", "核心定位", "Role"])
def test_four_visible_rows_resolve(title):
    assert blocked(header=f"| 组件 | 场景ID | {title} |") == set()


@pytest.mark.parametrize(
    "changes",
    [
        dict(header=""),
        dict(header="| 组件 | Role | 角色 |"),
        dict(header="| 组件 | 场景ID | 无关角色 |"),
        dict(header="| 组件 | 场景ID | 权限角色 |"),
        dict(header="| 组件 | 场景ID | 辅助角色 |"),
        dict(header="| 组件 | 备注 | 角色 |"),
        dict(row=ROW.replace("ID-001", "备注"), assertion=VISIBLE.replace("ID-001", "备注")),
        dict(header="| 组件 | 角色 | 组合角色 |"),
        dict(header="| 组件 | 组合角色 | 组合角色 |"),
        dict(header="| 名称 | 编号 | 角色 |"),
        dict(delimiter="|---|--|---|"),
        dict(row=ROW.replace("[组件甲]", "[组件乙]")),
        dict(assertion=VISIBLE.replace("组件甲", "组件乙")),
        dict(assertion=VISIBLE.replace("001", "002")),
        dict(assertion=VISIBLE.replace("说明", "")),
        dict(assertion="| 组件甲 | 角色说明甲 |"),
        dict(row=ROW.replace("ID-001", ""), assertion=VISIBLE.replace("ID-001", "")),
        dict(
            row=ROW.replace("角色说明甲", "组件甲不是指标甲的组成部分"),
            assertion=VISIBLE.replace("角色说明甲", "组件甲不是指标甲的组成部分"),
        ),
        *(dict(fault=f) for f in ("domain", "time", "document", "version", "unsigned")),
        *(dict(fault=f) for f in ("partial", "missing", "duplicate")),
    ],
)
def test_unverified_or_ambiguous_component_blocks_parent(changes):
    assert blocked(**changes) == {"指标甲"}


@pytest.mark.parametrize(
    "role",
    ["不属于指标甲的组成部分", "非指标甲组成部分", "不计入指标甲", "排除于指标甲", "独立于指标甲"],
)
def test_role_inherits_component_subject(role):
    def resolve(value):
        return blocked(
            row=ROW.replace("角色说明甲", value), assertion=VISIBLE.replace("角色说明甲", value)
        )

    assert resolve(role) == {"指标甲"}
    assert resolve(role.replace("指标甲", "指标甲乙")) == set()


@pytest.mark.parametrize("span", ["line", "bare", "whole"])
def test_receipt_replays_exact_bound_coordinates(span):
    batch = extract(whole=span == "whole")
    item = batch.physical_evidence[0]
    if span == "bare":
        bare = [f.model_copy(update=dict(source_span=f.expression)) for f in item.filters]
        item = item.model_copy(update=dict(filters=bare))
    rule = batch.formulas_and_grains[0].rule
    claim = SimpleNamespace(statement=rule)
    text = item.formula_span
    anchor = frozen_source(text)["anchor"]
    source = SimpleNamespace(anchor=anchor, fingerprint=draft.evidence_fingerprint(anchor, text))
    filters, rejected = {}, []
    candidate = replay._candidate(
        [claim],
        {id(claim): [(source, [item])]},
        filters,
        [""] * 6 + text.splitlines(),
        {},
        defaultdict(set),
        rejected,
    )
    assert candidate is not None and not rejected
    coordinates = [(f.expression, lines) for f, lines in filters[id(candidate)]]
    assert coordinates == [(LOW, [10]), (HIGH, [11])]
    assert replay._formula_grounded(item.formula, text, qualifications={SCOPE, LOW, HIGH})
    assert not replay._formula_grounded(item.formula, text, qualifications={SCOPE, LOW})


@pytest.mark.parametrize("whole", [False, True])
def test_exact_filters_keep_authenticated_spans(whole):
    batch = extract(whole=whole)
    item = batch.physical_evidence[0]
    assert batch.formulas_and_grains[0].rule.conditions == [SCOPE]
    assert item.formula_span == f"{BASE}\n+ {SCOPE}\n+ {LOW}\n+ {HIGH}"
    assert [(f.expression, f.source_span) for f in item.filters] == [
        (text, item.formula_span if whole else f"+ {text}") for text in (LOW, HIGH)
    ]


@pytest.mark.parametrize("clause", ["WHERE col_t >= end_time", "HAVING col_b = 1"])
def test_clause_prefixed_invented_conditions_are_rejected(clause):
    with pytest.raises(ValueError, match="物理公式不符"):
        extract(conditions=[SCOPE, clause])


@pytest.mark.parametrize("tail", ["\nNOT (\ncol_b = 1\n)", "\n/*\ncol_b = 1\n*/"])
def test_inner_negated_or_commented_filter_line_is_rejected(tail):
    block = f"{BASE}\n+ {SCOPE}\n+ {LOW}\n+ {HIGH}"
    source = frozen_source(block + tail)
    last = 6 + len(block.splitlines())
    rule = dict(
        target="指标甲",
        business_domain="域甲",
        object="对象甲",
        applicable_scope="范围甲",
        assertion="指标甲",
        statement_type="formula",
        formula="SUM(col_a)",
        conditions=[SCOPE, LOW, HIGH],
    )
    physical = dict(
        claim_index=0,
        formula="SUM(col_a)",
        evidence=dict(lines=[7, last]),
        filters=[
            dict(kind="REQUIRED", expression="col_b = 1", evidence=dict(lines=[last + 2, last + 2]))
        ],
    )
    answer = dict(
        claims=[dict(source_id=source["id"], lines=[7, last], rule=rule)],
        physical_evidence=[physical],
    )
    with pytest.raises(ValueError, match="筛选依据不符"):
        verify.materialize_stage2_extract_v3("指标甲", [source], answer, validate_public=False)


def test_full_width_space_continuation_and_replay_parity():
    with pytest.raises(ValueError, match="物理公式不符"):
        extract(prefix=True, conditions=[], filters=(), tail="\n\u3000+ 10")
    batch = extract(tail="\nWHERE col_b = 1")
    item = batch.physical_evidence[0]
    rule = batch.formulas_and_grains[0].rule
    claim = SimpleNamespace(statement=rule)
    full = item.formula_span + "\nWHERE col_b = 1"
    anchor = frozen_source(full)["anchor"]
    source = SimpleNamespace(anchor=anchor, fingerprint=draft.evidence_fingerprint(anchor, full))
    filters, rejected = {}, []
    cand = replay._candidate(
        [claim],
        {id(claim): [(source, [item])]},
        filters,
        [""] * 6 + full.splitlines(),
        {},
        defaultdict(set),
        rejected,
    )
    assert cand is not None and not rejected
    short = item.model_copy(update=dict(formula_span=BASE))
    assert (
        replay._candidate(
            [claim],
            {id(claim): [(source, [short])]},
            {},
            [""] * 6 + full.splitlines(),
            {},
            defaultdict(set),
            [],
        )
        is None
    )


def test_shared_context_component_cannot_bypass_subjectless_denial():
    parent = statement("指标甲", formula="指标甲 = 组件甲 + 组件乙")
    dep_a = statement(
        "组件甲",
        assertion="不属于指标甲的组成部分",
        object=parent.object,
        applicable_scope=parent.applicable_scope,
    )
    dep_b = statement(
        "组件乙",
        assertion="角色说明乙",
        object=parent.object,
        applicable_scope=parent.applicable_scope,
    )
    result = draft._formula_dependencies([parent, dep_a, dep_b], {"指标甲", "组件甲", "组件乙"}, {})
    assert result == {"指标甲"}
