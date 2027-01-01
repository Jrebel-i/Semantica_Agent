"""Synthetic Stage 2 decisions and frozen receipt replay."""

from types import SimpleNamespace

import pytest
from test_wave12_validator_fixes import ROLES, check

from semantica_agent.modules.distillation import semantic_decision as decision
from semantica_agent.modules.distillation.evidence_identity import Rule
from semantica_agent.modules.distillation.native_plan import _public_formula_annotations
from semantica_agent.modules.distillation.semantic_verify import BatchSemanticExtractV2
from semantica_agent.modules.distillation.synthesis_quarantine import _proof
from semantica_agent.modules.distillation.synthesis_records import digest
from semantica_agent.semantic_audit.contracts import SourceAuditVerdict, SourceObligationInventory
from semantica_agent.semantic_audit.wire import EvidenceIndex, ResolvedEvidence

PRED = "col_a IN ('V1', 'V2')"
TITLE = "标题（说明甲，说明乙）"
DRIFT = "FORMULA_OR_UNIT_DRIFT"


def sql(predicate=PRED):
    return f"SUM(CASE WHEN {predicate} THEN col_b ELSE 0 END)"


def rule(assertion, kind="definition", **fields):
    return {
        "statement_type": kind,
        "assertion": assertion,
        "target": "甲指标",
        "object": "甲项",
        "business_domain": "甲域",
        "applicable_scope": "口径变体",
        "unit": "不适用",
        "precision": "甲",
        "grain": "乙",
        "effective_from": None,
        "effective_to": None,
        "formula": assertion if kind == "formula" else None,
        **fields,
    }


def evaluate(
    source,
    rules,
    *,
    scopes=("", ""),
    spans=None,
    failures=(),
    value="说明甲",
    obligation_kind=None,
    separate_claims=False,
    physical_evidence=(),
):
    groups = dict(core_definitions=[], formulas_and_grains=[], filters_and_exclusions=[])
    ids = []
    for i, claim in enumerate(rules):
        group = {"formula": "formulas_and_grains", "filter": "filters_and_exclusions"}.get(
            claim["statement_type"], "core_definitions"
        )
        ids.append(f"r{i}")
        groups[group].append(
            dict(id=ids[-1], source_id="s", quote=source, mention_ids=["m"], rule=claim)
        )
    batch = BatchSemanticExtractV2(
        **groups,
        physical_evidence=list(physical_evidence),
        source_coverage=[dict(source_id="s", rule_ids=ids)],
        exceptions_and_boundaries=[],
        intra_batch_conflicts=[],
        unresolved_subterms=[],
    )
    stored = batch.subset(["s"])
    index = EvidenceIndex(())
    votes, inventories, receipts = {}, {}, {}

    def record(stage, role, turn, result):
        receipts[stage, role, turn] = SimpleNamespace(
            stage=stage,
            inputs=["s"],
            run_id="a",
            state="verified",
            result=result,
            digest=digest(result),
            checksum=digest(result),
            candidate_digest=digest(stored),
            request_ids=[stage],
        )

    for number, role in ROLES[: len(scopes)]:
        span = spans[number - 1] if spans else source
        kind = obligation_kind or ("EXCEPTION" if rules[0].get("formula") else "FACT")
        inventory = SourceObligationInventory(
            source_id="s",
            obligations=[
                dict(
                    id="o",
                    kind=kind,
                    polarity="NEUTRAL",
                    value_or_operator=value,
                    source_span=span,
                    applies_to=scopes[number - 1] or None,
                )
            ],
        )
        inventories[role] = [inventory]
        index.obligation_evidence[role, "s", "o"] = ResolvedEvidence(
            "s", "", 1, 1, None, None, span
        )
        if separate_claims:
            # Only r1 owns the label. r0 covers the same anchor without a label.
            inventory.obligations.append(
                inventory.obligations[0].model_copy(update={"id": "plain", "applies_to": None})
            )
            index.obligation_evidence[role, "s", "plain"] = index.obligation_evidence[
                role, "s", "o"
            ]
        failure = failures[number - 1] if failures else None
        disposition = {
            None: "COVERED",
            "CLASSIFICATION_LOSS": "DISTORTED",
            "MISSING_OBLIGATION": "MISSING",
        }[failure]
        vote = SourceAuditVerdict(
            source_id="s",
            verdict="FAIL_REPAIRABLE" if failure else "PASS",
            dispositions=[
                dict(obligation_id="plain", disposition="COVERED", claim_ids=["r0"]),
                dict(obligation_id="o", disposition="COVERED", claim_ids=["r1"]),
            ]
            if separate_claims
            else [
                dict(
                    obligation_id="o",
                    disposition=disposition,
                    claim_ids=[] if disposition == "MISSING" else ids,
                )
            ],
            defects=[dict(code=failure, severity="SUBSTANTIVE", quote=span, claim_id=ids[0])]
            if failure
            else [],
        )
        votes[role] = [vote]
        record(f"inv_{number}", role, 0, dict(inventories=[inventory.model_dump()]))
        for turn in (0, 1):
            record(f"audit_{number}", role, turn, dict(verdicts=[vote.model_dump()]))
    for turn, stage in enumerate(("extract", "repair")):
        record(stage, "primary", turn, stored)
    result, _ = decision.evaluate_sources(
        [dict(id="s", text=source)], batch, inventories, votes, list(votes), index, []
    )
    assert stored == batch.subset(["s"])
    return result, receipts


def test_heading_ignores_default_metadata():
    result, receipts = evaluate("## " + TITLE, [rule(TITLE, conditions=[], exceptions=[])])
    assert not result.defects_by_source["s"]
    assert "s" in result.accepted_source_ids
    with pytest.raises(ValueError):
        _proof(SimpleNamespace(fingerprint="s", reason="核验未通过 · " + DRIFT), receipts, ROLES)


def test_label_cannot_be_borrowed_from_another_claim_at_the_same_anchor():
    claims = [
        rule(sql(), "formula", conditions=[PRED], exceptions=[item])
        for item in ("甲类条件不为真时取0", "否则取0")
    ]
    result, _ = evaluate(
        sql(), claims, scopes=("甲指标在甲类条件",) * 2, value="0", separate_claims=True
    )
    assert {d.claim_id for d in result.defects_by_source["s"] if d.code == DRIFT} == {"r0"}


@pytest.mark.parametrize("item", ["FALSE 时取0", "否则取1", "否则取0;", "乙类条件不为真时取0"])
def test_shared_disposition_validates_each_branch_once(item):
    claims = [
        rule(sql(), "formula", conditions=[PRED], exceptions=[annotation])
        for annotation in ("否则取0", item, item)
    ]
    result, _ = evaluate(sql(), claims, value="0")
    for code in (DRIFT, "NEGATION_INVERSION"):
        assert sorted(d.claim_id for d in result.defects_by_source["s"] if d.code == code) == [
            "r1",
            "r2",
        ]


@pytest.mark.parametrize("suffix", [";", " -- comment", " /* comment */", " */"])
def test_dirty_case_source(suffix):
    source = sql() + suffix
    assert decision.outer_aggregate_kind(source) is None
    assert decision._conditional(source) is None
    claim = rule(source, "formula", conditions=[PRED], exceptions=["否则取0"])
    result, _ = evaluate(source, [claim], value="0")
    assert DRIFT in {d.code for d in result.defects_by_source["s"]}


@pytest.mark.parametrize(
    "fallback,item",
    [
        ("col_c", "ELSE col_c"),
        ("1 + 2", "ELSE 1 + 2"),
        ("0 OR col_c = 1", "FALSE OR UNKNOWN 时取0 OR col_c = 1"),
    ],
)
def test_expression_is_not_a_literal_fallback(fallback, item):
    assert proof(item, fallback=fallback) is None
    source = sql().replace("ELSE 0", f"ELSE {fallback}")
    claim = rule(source, "formula", conditions=[PRED], exceptions=[item])
    result, _ = evaluate(source, [claim], value=fallback)
    assert DRIFT in {d.code for d in result.defects_by_source["s"]}


@pytest.mark.parametrize("template", ["COUNT(DISTINCT {})", "COUNT({}, col_c)", "SUM({}) + 1"])
def test_unsupported_case_wrappers(template):
    source = template.format(sql()[4:-1])
    assert decision._conditional(source) is None
    claim = rule(source, "formula", conditions=[PRED], exceptions=["否则取0"])
    result, _ = evaluate(source, [claim], value="0")
    assert DRIFT in {d.code for d in result.defects_by_source["s"]}


@pytest.mark.parametrize(
    "metadata",
    [
        dict(unit="乙量"),
        dict(exceptions=["col_x > 7"]),
        dict(effective_from="2026-01-01"),
        dict(effective_to="2026-02-01"),
        dict(effective_from="2026-01-01", effective_to="2026-02-01"),
        dict(filters=["col_x > 7"]),
    ],
)
def test_heading_fact_does_not_authorize_invented_metadata(metadata):
    source = "## " + TITLE
    claim = rule(TITLE, conditions=[], exceptions=[])
    physical = []
    if "filters" in metadata:
        physical.append(
            dict(
                candidate_id="r0",
                formula=TITLE,
                formula_span=source,
                filters=[
                    dict(kind="REQUIRED", expression=metadata["filters"][0], source_span=source)
                ],
            )
        )
    else:
        claim.update(metadata)
    result, _ = evaluate(source, [claim], obligation_kind="FACT", physical_evidence=physical)
    assert any(
        d.severity == "SUBSTANTIVE" and d.code in {DRIFT, "TEMPORAL_DRIFT"}
        for d in result.defects_by_source["s"]
    )


def test_corroborated_label():
    claim = rule(
        sql(),
        "formula",
        conditions=[PRED, "甲类条件未判定为真时，取 0"],
        exceptions=["甲类条件未判定为真时，该记录对求和的贡献为 0。"],
    )
    result, receipts = evaluate(
        sql(),
        [claim],
        value="0",
        scopes=("甲指标在甲类条件未成立时", "甲指标计算中甲类条件未判定为真时"),
    )
    with pytest.raises(ValueError):
        _proof(
            SimpleNamespace(
                fingerprint="s", reason="核验未通过 · FORMULA_OR_UNIT_DRIFT, NEGATION_INVERSION"
            ),
            receipts,
            ROLES,
        )
    check(
        sql(),
        claim,
        [
            ("FORMULA", sql(), "REQUIRED"),
            ("CONDITION", PRED, "REQUIRED"),
            ("EXCEPTION", "0", "REQUIRED"),
        ],
        applies_to="甲指标在甲类条件未成立时",
    )
    assert not result.defects_by_source["s"]
    assert "s" in result.accepted_source_ids


def test_labels_do_not_cross_sources_with_identical_formulas():
    claim = rule(sql(), "formula", conditions=[PRED], exceptions=["甲类条件不为真时取0"])
    keys = ("a", "b")
    batch = BatchSemanticExtractV2(
        core_definitions=[],
        filters_and_exclusions=[],
        exceptions_and_boundaries=[],
        formulas_and_grains=[
            dict(id=k, source_id=k, quote=sql(), rule=claim, mention_ids=[k]) for k in keys
        ],
        source_coverage=[dict(source_id=k, rule_ids=[k]) for k in keys],
        intra_batch_conflicts=[],
        unresolved_subterms=[],
    )
    index = EvidenceIndex(())
    inventories, votes = {}, {}
    for number, role in ROLES:
        inventories[role], votes[role] = [], []
        for key in keys:
            scope = "甲指标在甲类条件" if key == "a" or number == 1 else "甲指标在乙类条件"
            inventories[role].append(
                SourceObligationInventory(
                    source_id=key,
                    obligations=[
                        dict(
                            id="o",
                            kind="EXCEPTION",
                            polarity="REQUIRED",
                            value_or_operator="0",
                            source_span=sql(),
                            applies_to=scope,
                        )
                    ],
                )
            )
            votes[role].append(
                SourceAuditVerdict(
                    source_id=key,
                    verdict="PASS",
                    dispositions=[dict(obligation_id="o", disposition="COVERED", claim_ids=[key])],
                )
            )
            index.obligation_evidence[role, key, "o"] = ResolvedEvidence(
                key, "", 1, 1, None, None, sql()
            )
    result, _ = decision.evaluate_sources(
        [dict(id=k, text=sql()) for k in keys], batch, inventories, votes, list(votes), index, []
    )
    assert set(result.accepted_source_ids) == {"a"}
    assert DRIFT in {d.code for d in result.defects_by_source["b"]}


def test_complement_with_owned_contribution():
    predicate = "NOT " + PRED
    source = sql(predicate)
    claim = rule(
        source,
        "formula",
        conditions=[predicate],
        exceptions=[PRED, "WHEN 条件为假或未知时，该记录对甲指标汇总的贡献为 0"],
    )
    check(
        source,
        claim,
        [
            ("FORMULA", source, "REQUIRED"),
            ("CONDITION", predicate, "REQUIRED"),
            ("FILTER", "'V1'", "EXCLUDED"),
            ("EXCEPTION", "0", "REQUIRED"),
        ],
    )


def proof(item, *, predicate=PRED, fallback="0", **context):
    kind = context.pop("agg_kind", "SUM")
    source = sql(predicate).replace("ELSE 0", f"ELSE {fallback}")
    source = source.replace("SUM", kind, 1) if kind else source[4:-1]
    predicate, test, fallback, *_ = decision._conditional(source)
    return decision.prove_case_fallback(
        item, predicate, fallback, test, agg_kind=decision.outer_aggregate_kind(source), **context
    )


@pytest.mark.parametrize("kind", ["SUM", "COUNT", "AVG", "MIN", "MAX"])
def test_outer_aggregate(kind):
    assert decision.outer_aggregate_kind(sql().replace("SUM", kind.lower())) == kind
    assert decision.outer_aggregate_kind(f"`{sql().replace('SUM', kind)}`") == kind


@pytest.mark.parametrize(
    "text",
    ["col_a", "SUM(col_a) + MAX(col_b)", "SELECT SUM(col_a)", "SUM(", "SUM(col_a); MAX(col_b)"],
)
def test_no_single_aggregate(text):
    assert decision.outer_aggregate_kind(text) is None


@pytest.mark.parametrize(
    "item",
    [
        "WHEN 条件为假或为未知时，该行取 0",
        "WHEN条件不成立或未知时，计为0",
        "WHEN 不满足该条件或未知时，该记录取值为0",
        "不满足条件或为未知时，记为0",
        "不满足此条件或未知时返回0。",
        "该条件未判定为真时，取 0",
        "上述条件不为真时取0",
        "此条件不为真时取0",
        "判断条件不为真时取0",
        "筛选条件未判定为真时取0",
        "col_a条件未判定为真时，取0",
        "col_a为假或未知时，取0",
        "条件未判定为真时，取0",
        "FALSE 或 UNKNOWN 时，该行返回 0",
        "UNKNOWN 或 FALSE 时，取0",
        "ELSE 0",
        "否则取0",
    ],
)
def test_complete_trigger(item):
    assert proof(item) == "complete"


@pytest.mark.parametrize(
    "kind,owner",
    [
        ("SUM", "甲指标求和"),
        ("SUM", "总和"),
        ("SUM", "甲项汇总"),
        (None, "甲指标"),
        (None, "甲项"),
    ],
)
def test_contribution(kind, owner):
    source = sql().replace("SUM", kind, 1) if kind else sql()[4:-1]
    item = f"条件不为真时，该行对{owner}的贡献记为 0。"
    claim = rule(source, "formula", conditions=[PRED], exceptions=[item])
    result, _ = evaluate(source, [claim], value="0")
    assert result.accepted_source_ids == {"s"}
    assert (
        proof(
            item,
            target="甲指标",
            object_name="甲项",
            agg_kind=kind,
        )
        == "complete"
    )


@pytest.mark.parametrize(
    "kind,owner",
    [
        (None, "求和"),
        (None, "汇总"),
        ("COUNT", "计数"),
        ("COUNT", "甲指标汇总"),
        ("COUNT", "求和"),
        ("AVG", "甲项均值"),
        ("AVG", "平均"),
        ("MIN", "最小值"),
        ("MAX", "最大值"),
        ("SUM", "甲项均值"),
        ("AVG", "甲指标计数"),
        ("SUM", "乙指标"),
        ("SUM", "甲指标乙指标汇总"),
    ],
)
def test_unproved_contribution(kind, owner):
    assert (
        proof(
            f"条件不为真时，对{owner}的贡献为0", target="甲指标", object_name="甲项", agg_kind=kind
        )
        is None
    )


def test_cross_catalog_columns_and_substantive_scope_restrictions_are_rejected():
    cross_cat = sql("cat1.db.t.col_a = cat2.db.t.col_a")
    claim = rule(
        cross_cat,
        "formula",
        conditions=["cat1.db.t.col_a = cat2.db.t.col_a"],
        exceptions=["甲类条件不为真时，取 0"],
    )
    res, _ = evaluate(
        cross_cat,
        [claim],
        value="0",
        scopes=("甲指标在甲类条件未成立时", "甲指标计算中甲类条件未判定为真时"),
    )
    assert DRIFT in {d.code for d in res.defects_by_source["s"]}
    assert not res.accepted_source_ids

    for bad_scope in ("col_x > 7", "2026-01-01 至 2026-01-31", "仅适用于订单金额 > 100 元"):
        scoped, _ = evaluate(
            "## " + TITLE,
            [rule(TITLE, applicable_scope=bad_scope, conditions=[], exceptions=[])],
        )
        assert scoped.defects_by_source["s"], bad_scope
        assert not scoped.accepted_source_ids


@pytest.mark.parametrize("fallback", ["-7", "'V1'", "NULL", "'a--b'", "'a;b'", "'a/*b*/'"])
def test_exact_literal(fallback):
    assert proof(f"条件不为真时返回{fallback}", fallback=fallback) == "complete"
    assert proof("条件不为真时返回7", fallback=fallback) is None


def test_coalesce_repetition_cannot_prove_a_literal_fallback():
    fallback = "COALESCE(col_c, 'a;b')"
    assert proof(f"ELSE {fallback}", fallback=fallback) is None
    assert proof(f"否则取{fallback}", fallback=fallback) is None


@pytest.mark.parametrize("literal", ["'a--b'", "'a;b'", "'a/*b*/'"])
def test_quoted_markers_survive_stage_two(literal):
    source = sql().replace("ELSE 0", f"ELSE {literal}")
    assert decision.outer_aggregate_kind(source) == "SUM"
    claim = rule(source, "formula", conditions=[PRED], exceptions=[f"否则取{literal}"])
    result, _ = evaluate(source, [claim], value=literal)
    assert result.accepted_source_ids == {"s"}


def test_explicit_single_column_label():
    subjects = frozenset({"甲类"})
    item = "甲类为假或未知时，取0"
    assert proof(item, allowed_subjects=subjects) == "complete"
    assert proof(item, predicate=PRED + " AND col_b = 1", allowed_subjects=subjects) is None
    assert proof(item) is None


@pytest.mark.parametrize("outcome", ["FALSE", "UNKNOWN"])
def test_one_sided(outcome):
    item = f"{outcome} 时取0"
    assert proof(item) == "partial"
    predicate, test, fallback, *_ = decision._conditional(sql())
    assert not decision._fallback_annotation(item, predicate, fallback, test)
    candidate = Rule(**rule(sql(), "formula", conditions=[PRED], exceptions=[item]))
    assert _public_formula_annotations(candidate) is None
    check(
        sql(),
        rule(sql(), "formula", conditions=[PRED, "否则取0"], exceptions=[item]),
        [("FORMULA", sql(), "REQUIRED")],
        DRIFT,
    )


@pytest.mark.parametrize(
    "item",
    [
        "TRUE 时，取0",
        "TRUE 或 UNKNOWN 时，取0",
        "条件为真或未知时取0",
        "条件为假时取0",
        "否则取1",
        "否则取'0'",
        "否则取NULL",
        "否则取-0",
        "否则取0 AND col_b",
        "否则取0 > 1",
        "否则取0--甲",
        "否则取0/*甲*/",
        "否则取0;",
        "否则取0。乙",
        "乙列条件未判定为真时取0",
        "条件未判定为真时，对的贡献为0",
        "条件未成立时取0",
        "条件不成立时取0",
        "条件不为真时，对乙指标汇总的贡献为0",
        "条件不为真时，对甲指标计数的贡献为0",
    ],
)
def test_conflicting_annotation(item):
    assert proof(item, target="甲指标", agg_kind="SUM") is None
    claim = rule(sql(), "formula", conditions=[PRED, "条件不为真时，取0"], exceptions=[item])
    check(sql(), claim, [("FORMULA", sql(), "REQUIRED")], DRIFT)


@pytest.mark.parametrize(
    "complement", ["NOT " + PRED, "col_a IN ('V1')", "col_a IN ('V1', 'V2', 'V3')"]
)
def test_complement_must_be_exact(complement):
    predicate = "NOT " + PRED
    claim = rule(
        sql(predicate), "formula", conditions=[predicate], exceptions=[complement, "否则取0"]
    )
    check(sql(predicate), claim, [("FORMULA", sql(predicate), "REQUIRED")], DRIFT)


@pytest.mark.parametrize("mutation", ["THEN col_c", "ELSE 1"])
def test_substituted_branch(mutation):
    changed = sql().replace("THEN col_b" if mutation.startswith("THEN") else "ELSE 0", mutation)
    claim = rule(changed, "formula", conditions=[PRED], exceptions=["条件不为真时，取0"])
    check(sql(), claim, [("FORMULA", sql(), "REQUIRED")], DRIFT)


@pytest.mark.parametrize(
    "label", ["未甲类", "除甲类", "甲或乙", "甲大于乙", "甲2", "甲_乙", "甲=乙", "甲，乙"]
)
def test_explicit_subjects_are_still_checked(label):
    assert proof(f"{label}条件不为真时取0", allowed_subjects=frozenset({label})) is None


@pytest.mark.parametrize(
    "scopes,spans,predicate",
    [
        (("甲指标在甲类条件，乙类条件",) * 2, None, PRED),
        (("甲指标在甲类条件",) * 2, None, "a.col_a = b.col_a"),
        (("甲指标在甲类条件",), None, PRED),
        (("甲指标在甲类条件", "甲指标在乙类条件"), None, PRED),
        (("甲指标在甲类条件",) * 2, (sql(), "ELSE 0"), PRED),
        (("甲指标在甲类条件",) * 2, None, PRED + " AND col_c = 'V3'"),
    ],
)
def test_label_requires_independent_same_anchor_evidence(scopes, spans, predicate):
    claim = rule(
        sql(predicate), "formula", conditions=[predicate], exceptions=["甲类条件不为真时，取0"]
    )
    result, _ = evaluate(sql(predicate), [claim], value="0", scopes=scopes, spans=spans)
    assert DRIFT in {d.code for d in result.defects_by_source["s"]}
    assert not result.accepted_source_ids


@pytest.mark.parametrize(
    "assertions",
    [
        ("标题（说明乙，说明甲）",),
        ("标题（说明甲，说明丙）",),
        ("仅标题（说明甲，说明乙）",),
        ("标题", "（说明甲，说明乙）"),
    ],
)
def test_changed_or_split_heading(assertions):
    result, _ = evaluate("## " + TITLE, [rule(a, conditions=[], exceptions=[]) for a in assertions])
    assert DRIFT in {d.code for d in result.defects_by_source["s"]}


@pytest.mark.parametrize(
    "kind,source,assertion,value,expected",
    [
        ("UNIT", "甲指标单位为甲量", "甲指标单位为乙量", "甲量", DRIFT),
        ("FACT", "甲项为 5", "甲项为 6", "5", DRIFT),
        ("FACT", "col_a > 5", "col_a < 5", "5", DRIFT),
        ("FACT", "SUM(col_a)", "SUM(col_b)", "SUM(col_a)", DRIFT),
        (
            "PERIOD",
            "2025-01-01 至 2025-02-01",
            "2025-01-01 至 2025-03-01",
            "2025-02-01",
            "TEMPORAL_DRIFT",
        ),
    ],
)
def test_substantive_grounding(kind, source, assertion, value, expected):
    claim = rule(assertion, conditions=[], exceptions=[])
    if kind == "UNIT":
        claim["unit"] = "乙量"
    result, _ = evaluate(source, [claim], value=value, obligation_kind=kind)
    assert expected in {d.code for d in result.defects_by_source["s"]}


@pytest.mark.parametrize(
    "item", ["条件不成立时，取0", "FALSE 时取0", "条件为假时取0", "否则取0;", "否则取0 -- 甲"]
)
def test_repetition_does_not_complete_partial_or_dirty_evidence(item):
    claim = rule(sql(), "formula", conditions=[PRED, item], exceptions=[item])
    check(sql(), claim, [("FORMULA", sql(), "REQUIRED")], DRIFT)


@pytest.mark.parametrize("failure", ["CLASSIFICATION_LOSS", "MISSING_OBLIGATION"])
def test_genuine_terminal_failure(failure):
    if failure == "CLASSIFICATION_LOSS":
        source = "## " + TITLE
        claim = dict(
            statement_type="process",
            assertion=TITLE,
            target="甲指标",
            business_domain="甲域",
            applicable_scope="口径变体",
        )
        result, receipts = evaluate(source, [claim], failures=(failure, failure))
        expected = {failure, "CONDITION_OMISSION"}
    else:
        source = "| col_a | col_a = 'V1' | 5 | 100.0% |"
        claim = rule(source, "filter", conditions=["col_a = 'V1'"], exceptions=[])
        result, receipts = evaluate(source, [claim], failures=(None, failure), value="5")
        expected = {failure}
    assert not result.accepted_source_ids
    assert {d.code for d in result.defects_by_source["s"]} == expected
    item = SimpleNamespace(fingerprint="s", reason="核验未通过 · " + ", ".join(sorted(expected)))
    assert _proof(item, receipts, ROLES)
    if failure == "CLASSIFICATION_LOSS":
        initial, first = evaluate(source, [rule(TITLE, conditions=[], exceptions=[])])
        assert initial.accepted_source_ids == {"s"}
        mixed = {
            slot: first[slot] if slot[2] == 0 else receipt for slot, receipt in receipts.items()
        }
        for number, role in ROLES:
            stage = f"audit_{number}"
            assert mixed[stage, role, 0].candidate_digest == digest(
                mixed["extract", "primary", 0].result
            )
            assert mixed[stage, role, 1].candidate_digest == digest(
                mixed["repair", "primary", 1].result
            )
            assert mixed[stage, role, 0].candidate_digest != mixed[stage, role, 1].candidate_digest
        with pytest.raises(ValueError):
            _proof(item, mixed, ROLES)
    with pytest.raises(ValueError):
        _proof(SimpleNamespace(fingerprint="s", reason="核验未通过 · " + DRIFT), receipts, ROLES)
    slot = ("audit_1", "verifier_1", 1)
    audit = receipts.pop(slot)
    with pytest.raises(KeyError):
        _proof(item, receipts, ROLES)
    receipts[slot] = audit
    audit.candidate_digest = digest("乙")
    with pytest.raises(ValueError):
        _proof(item, receipts, ROLES)
    audit.candidate_digest = digest(receipts["repair", "primary", 1].result)
    audit.result["verdicts"][0]["dispositions"][0]["claim_ids"] = ["r9"]
    audit.checksum = digest(audit.result)
    with pytest.raises(ValueError):
        _proof(item, receipts, ROLES)
