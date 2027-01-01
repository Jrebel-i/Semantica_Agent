"""Synthetic Stage 2 evidence and independently mutated binding fields."""

from dataclasses import replace
from types import SimpleNamespace

import pytest
from test_semantic_wire_v3 import frozen_source

from semantica_agent.modules.distillation import synthesis_quarantine
from semantica_agent.modules.distillation.semantic_decision import evaluate_sources
from semantica_agent.modules.distillation.semantic_verify import BatchSemanticExtractV2
from semantica_agent.modules.distillation.semantic_wire import Stage2EvidenceIndex
from semantica_agent.modules.distillation.synthesis_records import digest
from semantica_agent.semantic_audit.binding import SemanticClaimView as Claim
from semantica_agent.semantic_audit.binding import validate_semantic_binding
from semantica_agent.semantic_audit.contracts import (
    ObligationItem,
    SourceAuditVerdict,
    SourceObligationInventory,
)
from semantica_agent.semantic_audit.wire import (
    EvidenceIndex,
    InventoryWireV3,
    ResolvedEvidence,
    materialize_inventory_v3,
)


def bind(source, claim, literal, kind="UNIT", subject="metric_x", peers=(), polarity="REQUIRED"):
    item = ObligationItem(
        id="o",
        source_span=source,
        kind=kind,
        value_or_operator=literal,
        polarity=polarity,
        applies_to=subject,
    )
    evidence = ResolvedEvidence("s", "", 1, 1, None, None, source)
    return validate_semantic_binding(item, [claim], evidence, related_claims=(claim, *peers))


def decide(source, claim, items, companion=None, *, peers=(), links=None, missing=None):
    candidates = []
    for i, view in enumerate((claim, *peers)):
        rule = SimpleNamespace(**vars(view), object=view.object_name, applicable_scope=view.scope)
        candidates.append(
            SimpleNamespace(id=str(i), rule=rule, defaulted_fields=view.defaulted_fields)
        )
    batch = SimpleNamespace(
        grouped=lambda: {"s": candidates}, physical_evidence=[], source_coverage=[]
    )
    inventories, votes, index = {}, {}, EvidenceIndex(())
    for role, specs in zip(
        ("a", "b"), (items, items if companion is None else companion), strict=True
    ):
        obligations = []
        for i, (kind, polarity, literal, subject) in enumerate(specs):
            obligations.append(
                ObligationItem(
                    id=str(i),
                    source_span=source,
                    kind=kind,
                    value_or_operator=literal,
                    polarity=polarity,
                    applies_to=subject,
                )
            )
            index.obligation_evidence[role, "s", str(i)] = ResolvedEvidence(
                "s", "", 1, 1, None, None, source
            )
        inventories[role] = [SourceObligationInventory(source_id="s", obligations=obligations)]
        votes[role] = [
            SourceAuditVerdict(
                source_id="s",
                verdict="PASS",
                dispositions=[
                    dict(
                        obligation_id=o.id,
                        disposition="COVERED",
                        claim_ids=(links or {}).get(o.id, ["0"]),
                    )
                    for o in obligations
                    if (role, o.id) != missing
                ],
            )
        ]
    if missing == "b":
        del votes["b"]
    decision, _ = evaluate_sources(
        [dict(id="s", text=source)], batch, inventories, votes, ["a", "b"], index, []
    )
    return [d.code for d in decision.defects_by_source["s"]]


@pytest.mark.parametrize("assertion", ["P、Q | R", "| P、Q | R |"])
def test_two_cell_relationship(assertion):
    source = "| P、Q | R |"
    claim = Claim("definition", assertion, ("P、Q",))
    assert not bind(source, claim, "R", "CONDITION")
    for bad in (
        replace(claim, conditions=("P",)),
        replace(claim, conditions=("S",)),
        replace(claim, assertion="R | P、Q"),
        replace(claim, assertion="P、Q | 不得R"),
        replace(claim, exceptions=("R",)),
    ):
        assert bind(source, bad, "R", "CONDITION")
    for extra in ("\n| S | R |", "|", " S |"):
        assert bind(source + extra, claim, "R", "CONDITION")


@pytest.mark.parametrize("subject", ["metric_x", "metric_x的粒度"])
def test_grain_wrapper_is_local(subject):
    source = "粒度：以 `t.key_x` 为粒度；必须保留。"
    claim = Claim("definition", source, grain="`t.key_x`", target="metric_x")
    for value in ("`t.key_x`", "t.key_x"):
        assert not bind(source, replace(claim, grain=value), "t.key_x", "FACT", subject)
    for value in ("`t.key_x", "key_x", "t.Key_x", "t.key_y", "`t`.`key_x`"):
        assert bind(source, replace(claim, grain=value), "t.key_x", "FACT", subject)
    assert bind(source, replace(claim, assertion=source.split("；")[0]), "t.key_x", "FACT", subject)


@pytest.mark.parametrize("op", ["不等于", "不同于", "小于"])
def test_comparison_is_not_a_grain(op):
    clause = f"甲粒度{op}乙粒度"
    source = clause + "，P时可能导致R"
    claim = Claim("boundary", source, ("P时",))
    assert not bind(source, claim, "R", "FACT")
    assert bind(source, replace(claim, assertion=source.replace(op, "等于")), clause, "FACT")
    assert bind(source, replace(claim, exceptions=(clause,)), clause, "FACT")


def test_separate_fact_does_not_own_grain():
    source = "甲粒度：`key_x`；乙采用R。"
    claim = Claim("definition", "乙采用R", target="乙")
    assert not bind(source, claim, "R", "FACT", "乙的规则")


@pytest.mark.parametrize("separator", [" ", "，", "/"])
def test_number_bound_to_local_consequence(separator):
    trigger = "条件甲时"
    source = trigger + separator + "`x=0`，乙可选。"
    claim = Claim("definition", source, (trigger,))
    assert not bind(source, claim, trigger, "CONDITION")
    for changed in ("x=1", "x!=0", "z=0", "x=0%", ""):
        assert bind(
            source,
            replace(claim, assertion=source.replace("x=0", changed)),
            trigger,
            "CONDITION",
            peers=(claim,),
        )
    assert bind(source, replace(claim, conditions=("条件乙",)), trigger, "CONDITION")
    assert bind(source, claim, "x=0", "CONDITION")


@pytest.mark.parametrize("subject", ["metric_x", "metric_x的单位", "单位与方向"])
def test_measurement_property(subject):
    source = "| 单位与方向 | U；保留方向 |"
    claim = Claim(
        "definition",
        source.strip("| "),
        ("保留方向",),
        target="metric_x",
        object_name="单位与方向",
        unit="U",
    )
    assert not bind(source, claim, "U", subject=subject)
    assert not bind(source, replace(claim, assertion=source), "U", subject=subject)
    for bad in (
        replace(claim, conditions=()),
        replace(claim, unit="V"),
        replace(claim, object_name="其他"),
        replace(claim, assertion="单位与方向 | U"),
    ):
        assert bind(source, bad, "U", subject=subject)
    assert bind(source + "\n" + source, claim, "U", subject=subject)


@pytest.mark.parametrize("unit", ["U", "默认单位为 U"])
@pytest.mark.parametrize("literal", ["U", "默认单位为 U"])
def test_assignment(unit, literal):
    source = "默认单位为 U"
    claim = Claim("boundary", source, target="metric_x", unit=unit)
    for subject in ("metric_x", "metric_x的单位", "metric_x的默认单位"):
        assert not bind(source, claim, literal, subject=subject)
        for bad in (
            replace(claim, assertion="必须单位为 U"),
            replace(claim, unit="V"),
            replace(claim, target="metric_y"),
        ):
            assert bind(source, bad, literal, subject=subject)
        assert bind(source + "；单位为 V", claim, literal, subject=subject)
    assert bind(
        "选择 `field_a`", replace(claim, unit="`field_a`", assertion="选择 `field_a`"), "`field_a`"
    )


@pytest.mark.parametrize("sep", ["与", "和", "及", "、"])
def test_coordinated_measurements(sep):
    owners = "`a` / `b`"
    source = f"{owners}：甲值（U）{sep}乙值（U）"
    claim = Claim("definition", source, target="metric_x", object_name=owners, unit="U")
    subject = "a 与 b 的单位"
    assert not bind(source, claim, "U", subject=subject)
    assert not bind(source, claim, "乙值（U）", "DEFINITION", "b")
    for bad in (
        replace(claim, object_name="a"),
        replace(claim, object_name="b / a"),
        replace(claim, assertion=source.replace("乙值（U）", "乙值（V）")),
        replace(claim, assertion=source.replace("甲值", "乙值")),
    ):
        assert bind(source, bad, "U", subject=subject)
    conflict = source.replace("乙值（U）", "乙值（V）")
    assert bind(conflict, replace(claim, assertion=conflict), "U", subject=owners)
    for expr in ("与SUM(a)", "prefixSUM(a)", "SUM(b)"):
        assert bind(expr, Claim("definition", "SUM(a)"), expr, "FACT")


def test_wildcard_has_local_unit_and_prohibition():
    obj = "所有 `*_x` 字段"
    clause = obj + "为折算成 U 的值，不能混合。"
    source = "`a`：甲；" + clause
    peer = Claim("definition", "`a`：甲", target="metric_x", object_name="`a`")
    claim = Claim(
        "definition", clause, exceptions=("不能混合",), target="metric_x", object_name=obj, unit="U"
    )
    for subject in ("所有 *_x 字段", "metric_x所有 *_x 字段", obj):
        assert not bind(source, claim, "U", subject=subject, peers=(peer,))
        for wrong in ("所有 a_x 字段", "所有 x_* 字段", "所有 *_y 字段", "*_x 字段"):
            assert bind(source, replace(claim, object_name=wrong), "U", subject=subject)
        assert bind(source, replace(claim, exceptions=()), "U", subject=subject)
        assert bind(
            source, replace(claim, assertion=clause.replace("不能", "必须")), "U", subject=subject
        )


@pytest.mark.parametrize("negated", [True, False])
def test_case_annotations(negated):
    positive = "k IN ('X', 'Y')"
    predicate = ("NOT " if negated else "") + positive
    source = f"SUM(CASE WHEN {predicate} THEN v ELSE 0 END)"
    items = [
        ("FORMULA", "REQUIRED", source, "metric_x"),
        ("CONDITION", "REQUIRED", predicate, "metric_x"),
        ("EXCEPTION", "REQUIRED", "0", "metric_x"),
    ]
    explanation = f"WHEN {predicate} 的结果为 FALSE 或 UNKNOWN 时，"
    if negated:
        conditions = (predicate, explanation + "ELSE 0")
        exceptions = (positive + " 时不计入 v", explanation + "该行贡献 0")
        items.append(("FILTER", "EXCLUDED", "'X'", "metric_x"))
    else:
        conditions = (predicate + " THEN v",)
        exceptions = ("条件不为真时，该行取 0（ELSE 0）",)
    claim = Claim("formula", source, conditions, exceptions, formula=source, target="metric_x")
    assert not decide(source, claim, items)
    assert not decide(
        source, replace(claim, exceptions=((positive, "ELSE 0") if negated else ("ELSE 0",))), items
    )
    for prefix in ("非甲类型", "乙类别"):
        annotation = prefix + "条件不为真时，该行取 0（ELSE 0）"
        assert decide(source, replace(claim, exceptions=(*exceptions[:-1], annotation)), items)
    for prefix in ("该", "上述", "此", "k"):
        annotation = prefix + "条件不为真时，该行取 0（ELSE 0）"
        assert not decide(source, replace(claim, exceptions=(*exceptions[:-1], annotation)), items)
    for bad in (
        "TRUE -> ELSE 0",
        "FALSE OR UNKNOWN -> ELSE 1",
        "ELSE '0'",
        "ELSE NULL",
        "ELSE 0 AND q",
        "q",
    ):
        assert decide(source, replace(claim, exceptions=exceptions + (bad,)), items)
    for bad in (
        predicate.replace("'Y'", "'Z'"),
        predicate.replace(", 'Y'", ""),
        predicate + " THEN w",
        "q=1",
        positive if negated else "NOT " + positive,
    ):
        assert decide(source, replace(claim, conditions=(bad,)), items)
    for before, after in (("SUM", "AVG"), (" v ", " w "), ("0", "1"), ("'Y'", "'Z'")):
        assert decide(source, replace(claim, formula=source.replace(before, after)), items)


@pytest.mark.parametrize(
    "trigger,body,extra",
    [("甲不成立时", "不得选丙", "应排除甲"), ("乙不确定时", "要求校验", "已确定时不再选丁")],
)
def test_scoped_exclusion(trigger, body, extra):
    source = f"{trigger}，{body}；{extra}。"
    exceptions = (body, extra) if body.startswith("不") else (extra,)
    claim = Claim("exception", source, (trigger,), exceptions)
    assert not bind(source, claim, trigger, "CONDITION")
    for bad in (
        replace(claim, conditions=()),
        replace(claim, exceptions=("不得R",)),
        replace(claim, assertion=source.replace("不", "已")),
    ):
        assert bind(source, bad, trigger, "CONDITION")
    assert bind(source + "不得R。", replace(claim, exceptions=("不得R",)), trigger, "CONDITION")


def test_governing_sibling():
    first = "甲不成立时，不得选丙；应排除甲。"
    second = "如切换乙，须记录未选丁，不能并列。"
    source = first + second
    peer = Claim("exception", first, ("甲不成立时",), ("不得选丙", "应排除甲"), target="metric_x")
    claim = Claim("exception", second, ("甲不成立时", "如切换乙"), ("不能并列",), target="metric_x")
    fact = "须记录未选丁"
    assert not bind(source, claim, fact, "FACT", peers=(peer,))
    items = [
        ("CONDITION", "REQUIRED", peer.conditions[0], "metric_x"),
        ("FACT", "REQUIRED", fact, "metric_x"),
    ]
    links = {"0": ["0", "1"]}
    assert not decide(source, claim, items, peers=(peer,), links=links)
    both = {**links, "1": ["0", "1"]}
    assert not decide(source, claim, items, peers=(peer,), links=both)
    for changed in (
        replace(peer, assertion=first.replace("不得", "必须")),
        replace(peer, exceptions=peer.conditions),
    ):
        assert decide(source, claim, items, peers=(changed,), links=both)
    assert decide(
        source,
        replace(claim, assertion=second.replace("未", "已")),
        items,
        peers=(peer,),
        links=links,
    )
    for wrong in (
        replace(peer, filters=("k=y",)),
        replace(peer, exceptions=peer.conditions),
        replace(peer, assertion=first.replace("不得", "必须")),
        replace(peer, target="metric_y"),
        replace(peer, scope="S"),
        replace(peer, conditions=()),
        replace(peer, statement_type="reference"),
    ):
        assert bind(source, claim, fact, "FACT", peers=(wrong,))
    assert bind(
        source,
        replace(claim, conditions=peer.conditions),
        fact,
        "FACT",
        peers=(peer,),
    )


@pytest.mark.parametrize("exceptions", [(), ("明确指定乙时采用Y",)])
def test_scoped_alternative(exceptions):
    first, second = "未指定条件时采用X", "明确指定乙时采用Y"
    source = f"{first}。{second}。"
    peer = Claim("boundary", first, ("未指定条件时",), target="metric_x")
    claim = Claim("exception", second, ("明确指定乙时",), exceptions, target="metric_x")
    for kind, literal in (("EXCEPTION", second), ("SCOPE", "采用Y")):
        assert not bind(source, claim, literal, kind, peers=(peer,))
        for bad in (
            replace(claim, conditions=()),
            replace(claim, target="metric_y"),
            replace(claim, exceptions=("采用Y",)),
            replace(claim, assertion=second.replace("Y", "X")),
        ):
            assert bind(source, bad, literal, kind, peers=(peer,))


@pytest.mark.parametrize(
    "source", ["a, b, c：类别甲；c 仅代表类别乙", "| 组 | a, b, c | 类别甲；c 仅代表类别乙 |"]
)
def test_exclusive_member(source):
    claim = Claim("definition", source, exceptions=("c 仅代表类别乙",), target="metric_x")
    items = [
        ("DEFINITION", "REQUIRED", "仅代表类别乙", "c"),
        ("NEGATION", "EXCLUDED", "类别甲", "c"),
    ]
    assert not decide(source, claim, items)
    for bad in ("b 仅代表类别乙", "c 代表类别乙", "c 仅代表类别丙", "c 仅代表类别甲"):
        assert decide(source, replace(claim, exceptions=(bad,)), items)
    for kind in ("FACT", "DEFINITION"):
        other = [(kind, "NEUTRAL", "类别甲", "c")]
        assert decide(source, claim, items, other)
        assert decide(source, claim, other, items)
    assert decide(source, claim, [items[0], (*items[1][:3], "b")])
    assert decide(source, claim, [*items, ("DEFINITION", "REQUIRED", "类别甲", "c")])


@pytest.mark.parametrize(
    "source,trigger,part", [("| P | R |", "P", "P"), ("P或Q会导致R", "P或Q", "P")]
)
def test_positive_inventory_corroboration(source, trigger, part):
    claim = Claim("definition", source, (trigger,), target="metric_x")
    items = [("CONDITION", "EXCLUDED", part, "metric_x")]
    other = [("CONDITION", "REQUIRED", trigger, "metric_x")]
    assert not decide(source, claim, items, other)
    assert decide(source, claim, items)
    assert decide(source, claim, items, [("CONDITION", "REQUIRED", trigger, "metric_y")])
    for left, right in (("metric_x", "metric_x2"), ("metric_y", "metric_y"), (None, None)):
        assert decide(source, claim, [(*items[0][:3], left)], [(*other[0][:3], right)])
    for bad in (
        replace(claim, exceptions=(part,)),
        replace(claim, conditions=()),
        replace(claim, assertion=source.replace("R", "S")),
    ):
        assert decide(source, bad, items, other)
    for negative in ("P除外", "不得P", "k NOT IN ('P')"):
        changed = source.replace("P", negative)
        assert decide(
            changed,
            replace(claim, assertion=changed, conditions=(trigger.replace("P", negative),)),
            items,
            other,
        )


def test_projected_list_with_split_verifiers():
    source = "- P或Q，会导致R。"
    claim = Claim("boundary", source[2:], ("P或Q",), target="metric_x")
    items = [("CONDITION", "EXCLUDED", p, "metric_x的属性") for p in "PQ"]
    other = [("CONDITION", "NEUTRAL", p, "metric_x.attr") for p in "PQ"]
    assert not decide(source, claim, items, other)
    for missing in ("b", ("b", "0")):
        assert "EXCEPTION_OMISSION" in decide(source, claim, items, other, missing=missing)


@pytest.mark.parametrize("term", ["不得P", "P除外"])
def test_negative_trigger(term):
    claim = Claim("definition", "| P | R |", ("P",), ("P",), target="metric_x")
    items = [("CONDITION", "EXCLUDED", "P", "metric_x")]
    other = [("CONDITION", "REQUIRED", "P", "metric_x")]
    for conditions in (claim.conditions, ()):
        assert decide(f"| {term} | R |", replace(claim, conditions=conditions), items, other)


@pytest.mark.parametrize("assertion", ["R | P、Q", "P | R", "| P、Q | R |\n| S | R |"])
def test_copied_consequence(assertion):
    source = assertion if "\n" in assertion else "| P、Q | R |"
    assert bind(source, Claim("definition", assertion, ("R",)), "R", "CONDITION")
    partial = "| P、Q | S R |"
    assert bind(partial, Claim("definition", partial, ("R",)), "R", "CONDITION")


@pytest.mark.parametrize(
    "text,unit,attr",
    [
        ("默认字段名为 field_x", "field_x", "字段名"),
        ("默认颜色为 U", "U", "颜色"),
        ("颜色为 U", "U", "颜色"),
        ("应使用 `field_x`", "field_x", ""),
        ("采用 field_x", "field_x", ""),
        ("使用 tbl.col_a", "tbl.col_a", ""),
        ("字段为 field_x", "field_x", ""),
        ("字段为 `tbl.col_a`", "tbl.col_a", ""),
        ("使用 k", "k", ""),
    ],
)
def test_non_measurement(text, unit, attr):
    claim = Claim("boundary", text, target="metric_x", unit=unit)
    assert bind(text, claim, unit, subject="metric_x" + ("的" + attr if attr else ""))


@pytest.mark.parametrize("caption,tail", [("备注与说明", "保留方向"), ("单位与方向", "单位为 V")])
def test_bad_caption_or_qualifier(caption, tail):
    source = f"| {caption} | U；{tail} |"
    claim = Claim("definition", source, (tail,), target="metric_x", object_name=caption, unit="U")
    assert bind(source, claim, "U")
    assert bind(source, replace(claim, object_name=""), "U")


@pytest.mark.parametrize("quote", ["'", '"', "`", ""])
def test_sql_annotation_identity(quote):
    source = f"CONCAT({quote}甲(x)与乙(y){quote}, k)"
    claim = Claim("definition", source.replace("与", "、"))
    assert decide(source, claim, [("FACT", "REQUIRED", source, None)])


def test_wildcard_requires_all_clauses_and_subject():
    obj = "所有 `*_x` 字段"
    head = obj + "为折算成 U 的值"
    source = head + "；不能并列。"
    claim = Claim(
        "definition", source, exceptions=("不能并列",), target="metric_x", object_name=obj, unit="U"
    )
    assert not bind(source, claim, "U", subject=obj)
    assert bind(source, replace(claim, assertion=head, exceptions=()), "U", subject=obj)
    assert bind(source, replace(claim, object_name="所有 a_x 字段"), "U", subject=None)
    conflict = head + "，单位为 V"
    assert bind(conflict, replace(claim, assertion=conflict, exceptions=()), "U", subject=obj)


def test_grain_continuations():
    source = "粒度：以 `key_x` 为业务粒度，必须保留。"
    claim = Claim("definition", source, grain="`key_x`", target="metric_x")
    assert not bind(source, claim, "key_x", "FACT")
    assert bind(source, replace(claim, assertion=source.split("，")[0]), "key_x", "FACT")


@pytest.mark.parametrize("kind", ["DEFINITION", "BOUNDARY", "SCOPE", "CONDITION"])
def test_comparison_inversion(kind):
    source = "甲粒度不等于乙粒度"
    assert bind(source, Claim("boundary", source.replace("不", "")), source, kind)


def test_numeric_antecedent():
    source = "条件甲 x>0 时采用Y"
    for kind in ("definition", "boundary"):
        assert bind(source, Claim(kind, source, ("条件甲",)), "条件甲", "CONDITION")
    source = "条件甲时 `x=0`"
    claim = Claim("boundary", source, ("条件甲时",))
    assert bind(source, claim, "x=0", "CONDITION")
    assert not bind(source, replace(claim, conditions=("x=0",)), "x=0", "CONDITION")
    items = [("CONDITION", "REQUIRED", "条件甲时", None)]
    assert decide(
        source, claim, items, peers=(replace(claim, assertion="条件甲时"),), links={"0": ["0", "1"]}
    )


@pytest.mark.parametrize("kind", ["SCOPE", "CONDITION"])
def test_opposing_alternative(kind):
    first, second = "未指定条件时采用X", "明确指定乙时采用Y"
    source = f"{first}。{second}。"
    peer = Claim("boundary", first, ("未指定条件时",), target="metric_x")
    claim = Claim("exception", second, ("明确指定乙时",), target="metric_x")

    def specs(polarity):
        return [(kind, polarity, "采用Y", "metric_x"), ("FACT", "NEUTRAL", "采用X", "metric_x")]

    assert decide(
        source, claim, specs("EXCLUDED"), specs("REQUIRED"), peers=(peer,), links={"1": ["1"]}
    )


def test_defaulted_unit_cannot_prove_assignment():
    source = "默认单位为 U"
    claim = Claim("boundary", source, target="metric_x", unit="U", defaulted_fields=("unit",))
    assert decide(source, claim, [("UNIT", "REQUIRED", "U", "metric_x")])


@pytest.mark.parametrize(
    "source,assertion,kind,literal,polarity,expected",
    [
        ("| P、Q | R |", "R | P、Q", "CONDITION", "R", "REQUIRED", "CONDITION_OMISSION"),
        ("| 不得P | R |", "| P | R |", "CONDITION", "P", "EXCLUDED", "EXCEPTION_OMISSION"),
        (
            "甲粒度不等于乙粒度",
            "甲粒度等于乙粒度",
            "DEFINITION",
            "甲粒度不等于乙粒度",
            "REQUIRED",
            "NEGATION_INVERSION",
        ),
        ("默认颜色为 U", "默认颜色为 U", "UNIT", "U", "REQUIRED", "FORMULA_OR_UNIT_DRIFT"),
    ],
)
@pytest.mark.parametrize("blocking", [True, False])
def test_genuine_failure_proof_parity(
    monkeypatch, source, assertion, kind, literal, polarity, expected, blocking
):
    frozen = frozen_source(source, first=1)
    key = frozen["id"]
    roles = [(1, "verifier_1"), (2, "verifier_2")]
    rule = dict(
        target="metric_x",
        business_domain="D",
        object="metric_x",
        applicable_scope="S",
        effective_from=None,
        effective_to=None,
        statement_type="definition",
        assertion=assertion,
        formula=None,
        unit="U",
        precision="N",
        grain="G",
        conditions=[literal] if kind == "CONDITION" else [],
        exceptions=[literal] if polarity == "EXCLUDED" else [],
    )
    batch = BatchSemanticExtractV2(
        core_definitions=[
            dict(id="r", source_id=key, mention_ids=["persistent"], quote=source, rule=rule)
        ],
        formulas_and_grains=[],
        filters_and_exclusions=[],
        exceptions_and_boundaries=[],
        source_coverage=[dict(source_id=key, rule_ids=["r"])],
        intra_batch_conflicts=[],
        unresolved_subterms=[],
    )
    stored = batch.subset([key])
    receipts, inventories, votes = {}, {}, {}
    index = Stage2EvidenceIndex([frozen])

    def record(stage, role, turn, result):
        receipts[stage, role, turn] = SimpleNamespace(
            stage=stage,
            inputs=[key],
            run_id="run",
            state="verified",
            result=result,
            digest=digest(result),
            checksum=digest(result),
            candidate_digest=digest(stored),
            request_ids=[stage],
        )

    stages = ("extract",) if blocking else ("extract", "repair")
    for turn, stage in enumerate(stages):
        record(stage, "primary", turn, stored)
    for number, role in roles:
        item = dict(
            evidence=dict(lines=[1, 1]),
            kind=kind,
            value_or_operator=literal,
            polarity="REQUIRED" if number == 2 else polarity,
            applies_to="metric_x",
        )
        wire = InventoryWireV3(inventories=[dict(source_id=key, obligations=[item])])
        inventory = materialize_inventory_v3(
            wire, role=role, sources=index, expected_source_ids=(key,)
        ).inventories[0]
        oid = inventory.obligations[0].id
        vote = SourceAuditVerdict(
            source_id=key,
            verdict="PASS",
            dispositions=[dict(obligation_id=oid, disposition="COVERED", claim_ids=["r"])],
        )
        if blocking and number == 2:
            vote = SourceAuditVerdict(
                source_id=key,
                verdict="FAIL_BLOCKING",
                dispositions=[dict(obligation_id=oid, disposition="MISSING")],
                defects=[dict(code="MISSING_OBLIGATION", severity="SUBSTANTIVE", quote=source)],
            )
        inventories[role], votes[role] = [inventory], [vote]
        record(f"inv_{number}", role, 0, dict(inventories=[inventory.model_dump()]))
        for turn in range(len(stages)):
            record(f"audit_{number}", role, turn, dict(verdicts=[vote.model_dump()]))
    live, _ = evaluate_sources([frozen], batch, inventories, votes, list(votes), index, [])
    codes = {d.code for d in live.defects_by_source[key]}
    assert (key in live.blocking_source_ids) == blocking
    assert expected in codes and key not in live.accepted_source_ids
    replayed = []

    def capture(*args):
        result = evaluate_sources(*args)
        replayed.append(result[0].defects_by_source[key])
        return result

    monkeypatch.setattr(synthesis_quarantine, "evaluate_sources", capture)
    pending = SimpleNamespace(fingerprint=key, reason="核验未通过 · " + ", ".join(sorted(codes)))
    assert synthesis_quarantine._proof(pending, {key: receipts}, roles, frozen)
    assert replayed == [live.defects_by_source[key]] * len(stages)
    pending.reason += ", UNSUPPORTED_CLAIM"
    with pytest.raises(ValueError):
        synthesis_quarantine._proof(pending, {key: receipts}, roles, frozen)


@pytest.mark.parametrize("stmt", ["definition", "filter", "boundary"])
@pytest.mark.parametrize("extra", ["x=0 AND k='ABC'", "x=0 或 甲"])
def test_numeric_condition_rejects_ungrounded_restrictions(stmt, extra):
    source = "x=0"
    ok = Claim(stmt, source, ("x=0",), target="metric_x", object_name="metric_x")
    bad = replace(ok, conditions=(extra,))
    spec = [("CONDITION", "REQUIRED", "x=0", "metric_x")]
    assert not decide(source, ok, spec)
    assert "FORMULA_OR_UNIT_DRIFT" in decide(source, bad, spec)


def test_affirmative_trigger_resolves_descriptive_and_quoted_subjects():
    list_src = "- 甲操作或乙放大，会重复统计同一条目值。"
    list_claim = Claim(
        "boundary",
        "甲操作或乙放大，会重复统计同一条目值。",
        ("甲操作或乙放大",),
        target="目标指标",
        object_name="同一条目值",
    )
    assert not decide(
        list_src,
        list_claim,
        [
            ("CONDITION", "EXCLUDED", "甲操作", "目标指标汇总"),
            ("CONDITION", "EXCLUDED", "乙放大", "目标指标明细关联"),
        ],
        [
            ("CONDITION", "NEUTRAL", "甲操作", "目标指标汇总，甲操作会导致同一条目值重复统计"),
            ("CONDITION", "NEUTRAL", "乙放大", "目标指标汇总，乙放大会导致同一条目值重复统计"),
        ],
    )
    table_src = "| 仅纳入部分组件 | 已核算组件结果 |"
    table_claim = Claim(
        "definition",
        table_src,
        ("仅纳入部分组件",),
        target="总计指标",
        object_name="结果名称",
    )
    assert not decide(
        table_src,
        table_claim,
        [("CONDITION", "EXCLUDED", "仅纳入部分组件", "总计指标的输出命名")],
        [
            (
                "CONDITION",
                "REQUIRED",
                "仅纳入部分组件",
                "总计指标的输出命名规则中使用“已核算组件结果”的情形",
            )
        ],
    )
    # Ungrounded quote or ordinal suffix remains rejected.
    assert "EXCEPTION_OMISSION" in decide(
        table_src,
        table_claim,
        [("CONDITION", "EXCLUDED", "仅纳入部分组件", "总计指标甲")],
        [("CONDITION", "REQUIRED", "仅纳入部分组件", "总计指标使用“无关结果”的情形")],
    )


def test_measurement_table_qualification_and_composite_currency():
    row = "| 币种与方向 | U；保留字段实际符号 |"
    row_claim = Claim(
        "definition",
        "币种与方向 | U；保留字段实际符号",
        ("保留字段实际符号",),
        unit="U",
        target="目标指标",
        object_name="币种与方向",
        defaulted_fields=("precision", "grain"),
    )
    assert not decide(
        row,
        row_claim,
        [
            ("UNIT", "REQUIRED", "U", "目标指标的币种"),
            ("CONDITION", "REQUIRED", "保留字段实际符号", "目标指标的数值方向"),
        ],
    )
    assert "CONDITION_OMISSION" in decide(
        row,
        replace(row_claim, assertion="保留字段实际符号 | 币种与方向"),
        [("CONDITION", "REQUIRED", "保留字段实际符号", "目标指标的数值方向")],
    )
    prose = "2. 四个组件统一币种后才能相加；默认组合币种为 U。"
    prose_claim = Claim(
        "boundary",
        "四个组件统一币种后才能相加；默认组合币种为 U。",
        ("四个组件统一币种后才能相加",),
        unit="U",
        target="总计指标",
        object_name="总计指标",
        defaulted_fields=("precision", "grain"),
    )
    assert not decide(
        prose,
        prose_claim,
        [("UNIT", "NEUTRAL", "U", "总计指标的默认组合币种")],
        [("UNIT", "NEUTRAL", "默认组合币种为 U", "总计指标的组合币种")],
    )


def test_unmarked_antecedent_requires_corroborated_numeric_fact():
    src = "- **状态规则**：`code_a` 为数字码；已终止记录 `active_count=0`，相关关闭字段可能非空。"
    claim = Claim(
        "definition",
        "已终止记录 `active_count=0`，相关关闭字段可能非空。",
        ("已终止记录",),
        target="某指标表",
        object_name="已终止记录",
        defaulted_fields=("unit", "precision", "grain"),
    )
    inv_a = [
        ("CONDITION", "REQUIRED", "已终止记录", "active_count 规则"),
        ("FACT", "REQUIRED", "0", "已终止记录的 active_count 等于的数值"),
    ]
    inv_b = [("FACT", "REQUIRED", "0", "已终止记录的 active_count 等于零")]
    assert not decide(src, claim, inv_a, inv_b)
    # Without corroborated FACT, fails closed.
    assert "FORMULA_OR_UNIT_DRIFT" in decide(
        src,
        claim,
        [("CONDITION", "REQUIRED", "已终止记录", "active_count 规则")],
        [("CONDITION", "REQUIRED", "已终止记录", "active_count 规则")],
    )
    # Mutating numeric consequence fails closed.
    assert "FORMULA_OR_UNIT_DRIFT" in decide(
        src,
        replace(claim, assertion="已终止记录 `active_count=1`，相关关闭字段可能非空。"),
        inv_a,
        inv_b,
    )

