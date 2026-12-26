"""S16 #85. Frozen migration requests, evidence ownership and reduction recovery."""

import json
from hashlib import sha256
from itertools import product
from types import SimpleNamespace
from typing import get_args

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from test_document_batches import _wave5_plan_args
from test_evidence_ledger import rule
from test_phase5_holdout_and_mutations import POLICY, MemoryCalls
from test_semantic_wire_v3 import frozen_source
from test_stage2_wave_b import materialize

from semantica_agent.modules.distillation import (
    formula_syntax,
    semantic_pipeline,
    semantic_reduce,
    semantic_verify,
)
from semantica_agent.modules.distillation.evidence_identity import Rule
from semantica_agent.modules.distillation.semantic_verify import check_run_public_isolation
from semantica_agent.modules.distillation.synthesis_router import EvidenceStatus
from semantica_agent.modules.documents import batches
from semantica_agent.modules.documents import semantic_migration as migration
from semantica_agent.modules.documents.migrator import DualModelCallError, migration_prompts
from semantica_agent.request_budget import ModelBudget
from semantica_agent.semantic_audit.grounding import parse_formula_ast

LEAK = "核验未通过 · PHYSICAL_LEAK"


def published(field, text):
    if field in ("formula", "formula_assertion"):
        return Rule.model_validate(
            rule(
                statement_type="formula",
                assertion=text if field == "formula_assertion" else "按口径核算",
                formula=text if field == "formula" else "实付 - 退款",
            )
        )
    value = [text] if field in ("conditions", "exceptions") else text
    return Rule.model_validate(rule(**{field: value}))


@given(
    token=st.sampled_from(("Amount", "net_amount", "秘密金额", "秘密表", "秘密标志")),
    index=st.integers(1, 999),
    field=st.sampled_from(
        (
            "assertion",
            "conditions",
            "exceptions",
            "applicable_scope",
            "formula",
            "formula_assertion",
        )
    ),
)
def test_restricted_name_requires_its_own_source(token, index, field):
    name = f"{token}{index}"
    claim = published(field, f"SUM({name})" if field == "formula" else f"按 {name} 统计")
    rules = {"left": [claim], "right": [claim]}
    texts = {"left": f"SUM({name})", "right": "业务说明按全量非测试单统计"}
    for missing in ("right", "left"):
        assert check_run_public_isolation(
            rules, {}, extra_restricted=[name], source_texts=texts
        ) == {missing: LEAK}
        texts["left"], texts["right"] = texts["right"], texts["left"]


@given(
    column=st.sampled_from(("Amount", "gross_sales", "秘密金额")),
    suffix=st.integers(0, 999),
    persisted=st.booleans(),
)
def test_discovered_formula_support_is_local_and_independent_of_order(column, suffix, persisted):
    name = f"{column}{suffix}"
    expression = f"SUM({name})"
    claim = published("formula", expression)
    visible = published("assertion", f"按 {name} 统计")
    texts = {"empty": "业务口径", "owner": expression}
    for keys in (("empty", "owner"), ("owner", "empty")):
        rules = {key: [visible if persisted else claim] for key in keys}
        metadata = {key: {"fp": {"rule": claim.model_dump()}} for key in keys} if persisted else {}
        assert check_run_public_isolation(rules, metadata, source_texts=texts) == {"empty": LEAK}
        # An invented formula with no supporting source cannot blacklist a business term.
        assert check_run_public_isolation(rules, metadata, source_texts={}) == {}


@given(
    field=st.sampled_from(("formula", "formula_assertion", "assertion", "display_label")),
    rejected=st.sampled_from(("zone-a/private.md", "ｚｏｎｅ－ａ／记录", "password=" + "x" * 8)),
    suffix=st.integers(0, 9999),
)
def test_sensitive_or_internal_values_remain_private_even_in_the_source(field, rejected, suffix):
    value = f"{rejected}{suffix}"
    claim = published(field, value)
    assert check_run_public_isolation({"s": [claim]}, {}, source_texts={"s": value}) == {"s": LEAK}


@given(
    column=st.sampled_from(("Column", "Amount", "gross_sales", "秘密金额")),
    function=st.sampled_from(("SUM", "AVG", "COUNT", "MIN", "MAX")),
    brackets=st.sampled_from(("()", "（）", "﹙﹚", "⁽⁾", "₍₎")),
    gap=st.sampled_from(("", " ", "\t", "\u200b", "\ufeff", "\x01")),
    split=st.integers(1, 5),
    suffix=st.integers(0, 99),
    prose=st.sampled_from(("{}", "按 {} 汇总", "按{}汇总", "按业务口径计算 {}，仅当结算后")),
)
def test_interrupted_split_requires_aggregate_support_before_sibling_results(
    column, function, suffix, prose, brackets, gap, split
):
    expression = f"{function}({column}{suffix})"
    position = len(function) if gap.isspace() else min(split, len(function))
    head = function[:position] + gap + function[position:]
    visible = f"{head}{brackets[0]}{column}{suffix}{brackets[1]}"
    record = published("assertion", prose.format(visible))
    if brackets != "()" or gap not in ("", " ", "\t"):
        assert not formula_syntax.aggregate_operands(visible)
        assert not formula_syntax.verbatim_aggregate_operands(visible)
    assert check_run_public_isolation(
        {"a": [record], "b": [record]}, {}, source_texts={"a": expression, "b": "业务说明"}
    ) == {"b": LEAK}


@given(
    gap=st.sampled_from(("\u200b", "\ufeff", "\u2060", "\x01")),
    suffix=st.integers(0, 99),
)
def test_aggregate_formatting_preserves_identifiers_and_comments(gap, suffix):
    first, second = f"A{gap}mount{suffix}", f"Cost{suffix}"
    record = published("assertion", f"SUM({first}) -- note\n+ MAX{gap}({second})")
    sources = {
        "owner": f"{first} {second}",
        "different": f"Amount{suffix} {second}",
        "missing": first,
    }
    assert check_run_public_isolation(
        {key: [record] for key in sources}, {}, source_texts=sources
    ) == {"different": LEAK, "missing": LEAK}
    literal = published("assertion", f"按COUNT{gap}(*) 和 SUM﹙{suffix}﹚统计")
    assert check_run_public_isolation({"s": [literal]}, {}, source_texts={"s": "业务说明"}) == {}


@given(
    function=st.sampled_from(("SUM", "COUNT", "AVG", "MIN", "MAX")),
    field=st.sampled_from(("conditions", "exceptions")),
    suffix=st.integers(0, 999),
    template=st.sampled_from(("db.orders{}", "SUM(price{})", "status{} >= 10", "Review AMOUNT{}")),
)
def test_single_aggregate_needs_separate_support_for_extra_qualifiers(
    function, field, suffix, template
):
    formula = f"{function}(Amount{suffix})"
    extra = template.format(suffix)
    claim = rule(statement_type="formula", formula=formula, **{field: [extra]})
    item = dict(claim_index=0, formula=formula, evidence=dict(lines=[7, 7]))
    with pytest.raises(ValueError, match="筛选依据不符"):
        materialize(frozen_source(formula), claim, physical=[item])
    supported = frozen_source(f"{formula}\n{extra}")
    result = materialize(supported, claim, lines=(7, 8), physical=[item])
    assert getattr(result.formulas_and_grains[0].rule, field) == [extra]
    for conditional in (
        f"{function}(CASE WHEN segment = 1 THEN Amount{suffix} ELSE 0 END)",
        f"SUM(Amount{suffix}) FILTER(WHERE segment=1)",
        "COUNT_IF(in_segment_one)",
        f"MAX_BY(Amount{suffix}, segment=1)",
    ):
        qualifier = "第一组优先" if field == "conditions" else "其他分组不优先"
        claim.update(formula=conditional, **{field: [qualifier]})
        item["formula"] = conditional
        result = materialize(frozen_source(conditional), claim, physical=[item])
        assert getattr(result.formulas_and_grains[0].rule, field) == [qualifier]


@given(
    fragments=st.lists(
        st.sampled_from(
            (
                ("按 {} 统计", True),
                ("xnot ({})", True),
                ("/*条件*/ ({})", True),
                ("/* {} */", False),
                ("-- {}\n", False),
                ("'{}'", False),
                ("'left''{} # /*'", False),
                ('"left\\"{} --"', False),
                ("`/* # -- */` {}", True),
                ("# {}\r\n", False),
                ("! {}", False),
                ("NOT ( /*注释*/ ({}))", False),
                ("({}) /*注释*/ IS NOT TRUE", False),
                ("+ (/*注释*/ {})", False),
                ("({}) - 1", False),
                ("_{}", False),
                ("{}0", False),
            )
        ),
        min_size=1,
        max_size=24,
    ),
    suffix=st.integers(0, 999),
    tail=st.sampled_from(("", "'{}", '"{}', "#{}", "--{}", "/*{}", "'{}\\")),
)
def test_repeated_predicates_keep_only_independently_positive_offsets(fragments, suffix, tail):
    predicate = f"state={suffix}"
    span = ""
    expected = []
    for template, positive in fragments:
        piece = template.format(predicate)
        if positive:
            pos = len(span) + piece.index(predicate)
            expected.append((pos, pos + len(predicate)))
        span += piece + "；"
    span += tail.format(predicate)
    flags = dict(semantic_expr=True, reject_negation=True)
    assert semantic_verify._matching_occurrences(predicate, span, **flags) == expected
    assert semantic_verify._exact_occurrence(predicate, span, **flags) == bool(expected)


@given(
    predicate=st.booleans(),
    suffix=st.integers(0, 999),
    count=st.integers(1, 16),
    insert=st.integers(0, 16),
)
def test_only_an_independent_positive_clause_can_confirm_repeated_evidence(
    predicate, suffix, count, insert
):
    if predicate:
        confirm = semantic_verify._grounded_filter_expression
        expression = f"state={suffix}"
        rejected = f"NOT (/*条件*/ {expression})"
    else:
        confirm = semantic_verify._grounded_formula_expression
        expression = f"SUM(Amount{suffix})"
        rejected = f"({expression}) /*计算*/ + 1"
    fragments = [rejected] * count
    assert not confirm(expression, "；".join(fragments))
    fragments.insert(insert, f"按 {expression} 汇总")
    assert confirm(expression, "；".join(fragments))
    assert confirm(expression, expression)


@settings(max_examples=4, deadline=5000, derandomize=True)
@given(
    count=st.integers(1050, 1500),
    offset=st.integers(0, 1500),
    suffix=st.integers(1, 999),
)
def test_deep_conjunction_only_supports_independently_required_filters(count, offset, suffix):
    formula, predicate = "SUM(Amount)", f"paid={suffix}"
    claim = rule(statement_type="formula", formula=formula)
    item = dict(
        claim_index=0,
        formula=formula,
        evidence=dict(lines=[7, 7]),
        filters=[dict(kind="REQUIRED", expression=predicate, evidence=dict(lines=[8, 8]))],
    )
    parts = [f"v{i}=1" for i in range(count)]
    pos = min(offset, count)
    parts.insert(pos, predicate)
    for template in ("{}", "NOT ({})", "({} OR hold=1)"):
        parts[pos] = template.format(predicate)
        span = " AND ".join(parts)
        source = frozen_source(f"{formula}\n{span}")
        if template == "{}":
            batch = materialize(source, claim, physical=[item])
            assert batch.physical_evidence[0].filters[0].expression == predicate
        else:
            with pytest.raises(ValueError, match="筛选依据不符"):
                materialize(source, claim, physical=[item])


@given(
    identifiers=st.lists(st.integers(min_value=0), min_size=1, max_size=16, unique=True),
    reason=st.sampled_from(
        (
            semantic_reduce._CONFLICT,
            semantic_reduce._REVIEW,
            semantic_reduce._LIMIT,
            semantic_reduce._BUDGET,
            "UNRESOLVED_REFERENCE",
        )
    ),
)
def test_deferred_reduce_preserves_rules_and_finalizes_decided_conflicts(identifiers, reason):
    links = [dict(index=k, status="VERIFIED", reason="独立核验一致") for k in identifiers]
    item = SimpleNamespace(status="VERIFIED", rules=links)
    expected = "CONFLICTED" if reason == semantic_reduce._CONFLICT else "VERIFIED"
    expected_links = [
        dict(link, status=expected, reason=reason) if expected == "CONFLICTED" else dict(link)
        for link in links
    ]
    for _ in range(2):
        semantic_pipeline._apply_issue(item, reason, v2=True, deferred=True)
        assert (item.status, item.reason, item.rules) == (expected, reason, expected_links)


@given(
    stem=st.sampled_from(("Amount", "raw_net", "秘密金额", "客户表")),
    suffix=st.integers(0, 9999),
)
def test_normalized_name_does_not_match_longer_column(stem, suffix):
    name = f"{stem}{suffix}"
    fullwidth = "".join(chr(ord(c) + 0xFEE0) if c.isascii() else c for c in name)
    rule = published("assertion", f"按 {fullwidth} 统计")
    assert check_run_public_isolation(
        {"s": [rule], "t": [rule]},
        {},
        extra_restricted=[name],
        source_texts={"s": name.swapcase(), "t": name + "0"},
    ) == {"t": LEAK}


@given(
    text=st.text(alphabet="测试导航金额词条0123456789ABC", min_size=1, max_size=48),
    window=st.integers(8000, 65536),
    changed=st.integers(0, 1),
    navigation=st.booleans(),
)
def test_navigation_digest_replays_historical_defaults_but_binds_active_flags(
    text, window, changed, navigation
):
    budget = ModelBudget(window=window, output=1024, margin=512)
    models = [batches.Model(name, budget) for name in ("g", "v")]
    pieces = [batches.Piece([dict(line_no=1, section_id="s", text=text)], [])]
    source = sha256(text.encode()).hexdigest()
    profile = dict(anchor_rule=batches.SOURCE_RULE) if navigation else {}
    args = (profile, "v", source, "url")
    identity = [batches.PLAN_VERSION, migration_prompts(budget, False), *args]
    requests = [
        batches.serialize_request(stage, model.name, budget, **profile).decode()
        for stage, model in zip(("generate", "verify"), models, strict=True)
        if navigation
    ]
    payload = json.dumps(pieces[0].payload({}), sort_keys=True, ensure_ascii=False).encode()
    changed_models = models.copy()
    changed_models[changed] = batches.Model(
        models[changed].name, budget.model_copy(update={"omit_temperature": True})
    )
    for explicit, nulls in product((False, True), repeat=2):
        fields = dict(window=window, output=1024, margin=512)
        if explicit:
            fields["omit_temperature"] = False
        if nulls:
            fields.update(audit_output=None, audit_target_input=None, audit_response_bytes=None)
        header = [*identity, [(model.name, fields) for model in models], *requests]
        stored = sha256(json.dumps(header, sort_keys=True).encode() + payload).hexdigest()
        if not explicit and not nulls:
            assert batches.plan_digest(*args, models, pieces) == stored
        assert batches.plan_digest(*args, models, pieces, frozen_digest=stored) == stored
        assert batches.plan_digest(*args, changed_models, pieces, frozen_digest=stored) != stored
        assert batches.plan_digest(*args, models, [], frozen_digest=stored) != stored


@given(suffix=st.text(alphabet="abc019_", max_size=16))
def test_cross_line_schema_can_shrink_requests_without_changing_frozen_offsets(suffix):
    name = "col_a" + suffix
    lines = [
        dict(line_no=1, section_id="s", text=f"按 {name} 统计"),
        dict(line_no=2, section_id="s", text=name),
    ]
    profile = dict(
        anchor_rule=batches.VERIFY_RULE,
        preflight_policy=batches.PREFLIGHT_BOUNDED_VERIFY,
        review_protocol=batches.REVIEW_PROTOCOL,
        review_guidance={"generate": "", "verify": ""},
        reference_checks=[dict(line=2, reason="column_exists", column=name, table="t", proof=1)],
    )
    budget = ModelBudget(window=8000, output=512, margin=256)

    def required(rows):
        payload = batches.Piece(rows, []).payload(profile)
        request = batches.serialize_request(
            "verify", "v", budget, **payload, generated_payload=batches.EMPTY
        )
        return len(request) + budget.margin + 2 * budget.output

    # Once the table row enters the batch, its off-page hint disappears.
    full = required(lines)
    assert full < required(lines[:1])
    tight = budget.model_copy(update={"window": full})
    models = [batches.Model(model, tight) for model in ("g", "v")]
    pieces = batches.plan(profile, lines, [dict(title="标题", start_line=1, level=1)], *models)
    assert [piece.lines for piece in pieces] == [
        [dict(row, start_offset=0, end_offset=len(row["text"]))] for row in lines
    ]


def test_matching_pilot_receipt_keeps_original_recovery_policy():
    for window, notes, navigation in product((8000, 16384, 65536), (False, True), (False, True)):
        args = _wave5_plan_args(["标题"], window=window)
        deployment, _, profile = args[:3]
        deployment.zone_a_model_budgets = deployment.platform_model_budgets.copy()
        deployment.zone_a_navigation_context = navigation
        deployment.zone_a_disable_thinking_models = ("v",)
        if notes:
            profile["review_notices"] = [dict(code="NAVIGATION_PREVIEW", start_line=1)]
        models, current, recover = batches.migration_plan(*args, None, False)
        assert recover
        # The pilot could carry guidance, but no notices or decision protocol.
        distinguishable = window == 65536 or (notes and window == 16384)
        assert batches.migration_plan(*args, current[2], False) == (
            models,
            current,
            distinguishable,
        )


@given(
    n=st.integers(0, 9999),
    marks=st.text(alphabet="。；;", max_size=16),
    quote=st.sampled_from(("'", '"', "`")),
)
def test_assignment_preserves_nested_equality_and_numeric_period(n, marks, quote):
    rhs = f"SUM(CASE WHEN kind={quote}a=b{quote} THEN amount ELSE {n} END){marks}"
    split = formula_syntax.split_top_level_assignment
    assert split(f"指标 = {rhs}") == ("指标", rhs)
    assert split(rhs) == (None, rhs)
    expression = f"amount + {n}"
    assert parse_formula_ast(f"指标 = {expression}{marks}", allow_assignment=True) == (
        parse_formula_ast(expression)
    )
    assert parse_formula_ast(f"指标 = {expression}.{marks}", allow_assignment=True) is None


@settings(max_examples=48, derandomize=True, deadline=2000)
@given(
    indexes=st.lists(st.integers(1, 999), min_size=2, max_size=5, unique=True),
    position=st.one_of(st.integers(-1, 6), st.booleans(), st.none()),
    copies=st.integers(1, 4),
)
def test_harvest_uses_only_matching_owners_for_omitted_evidence(indexes, position, copies):
    sources = [
        frozen_source(f"amount{i}\nflag{i}=1\n" + "甲" * 256 + f"SUM(code{i})") for i in indexes
    ]
    claims = [
        dict(source_id=source["id"], rule=dict(formula=f"amount{i}"))
        for source, i in zip(sources, indexes, strict=True)
    ]
    item = dict(
        claim_index=position,
        evidence=dict(ref="e2"),
        filters=[dict(kind="REQUIRED", evidence=dict(lines=8))],
    )
    owners = indexes
    if type(position) is int and 0 <= position < len(indexes):
        owners = [indexes[position]]
    raw = dict(claims=claims, physical_evidence=[item] * copies)
    index = semantic_verify.Stage2EvidenceIndex(sources)
    assert semantic_verify.harvest_wire_physical(raw, sources=index) == {
        f"{field}{i}" for i in owners for field in ("amount", "flag", "code")
    }


@given(
    function=st.sampled_from(("substring", "trim")),
    stem=st.sampled_from(("amount", "金额", "gross_sales")),
    suffix=st.integers(0, 999),
    for_filter=st.booleans(),
)
def test_incomplete_known_sql_calls_keep_recoverable_identifiers(
    function, stem, suffix, for_filter
):
    column = f"{stem}{suffix}"
    assert semantic_verify._physical_evidence_fragments(
        f"{function}({column}", for_filter=for_filter
    ) == {column}


def _replacement_wire(revision):
    return {
        "original": migration._ORIGINAL_WIRE,
        "wave_c": migration._WAVE_C_WIRE,
        "wave_e": migration._WAVE_E_WIRE,
    }[revision]


@settings(deadline=2000, derandomize=True)
@given(
    revision=st.sampled_from(("original", "wave_c", "wave_e")),
    project=st.sampled_from(("knowledge_only", "warehouse")),
    text=st.text(alphabet="订单金额元税额0123456789ABC_()", min_size=1, max_size=100),
)
def test_frozen_replacement_plan_selects_only_its_wire_and_source(project, text, revision):
    wire = _replacement_wire(revision)
    lines = [dict(line_no=1, section_id="s1", text=text)]
    args = (
        SimpleNamespace(zone_a_max_batch_bytes=None),
        POLICY,
        lines,
        [dict(section_id="s1")],
        "v1",
        sha256(text.encode()).hexdigest(),
        project,
    )
    pieces, digest = migration.prepare_plan(
        *args,
        legacy_replacement=True,
        replacement_wire=wire,
    )
    assert migration.prepare_task_plan(*args, frozen_replacement_digest=digest) == (
        pieces,
        digest,
        wire,
    )
    lines[0]["text"] += "元"
    with pytest.raises(DualModelCallError) as changed:
        migration.prepare_task_plan(*args, frozen_replacement_digest=digest)
    assert changed.value.code == "BATCH_PLAN_CHANGED"


@pytest.mark.parametrize("project", ["knowledge_only", "warehouse"])
@pytest.mark.parametrize("revision", ["original", "wave_c", "wave_e", "current"])
def test_stage1_dispatch_matches_the_selected_plan(project, revision):
    from test_stage1_semantic_v2 import Gateway

    from semantica_agent.modules.documents.migrator import HttpPlatformDualModelClient

    # The second span needs repair. The last two sections cannot fit in one piece.
    text = ["# Alpha", "# Beta", "x" * 540, "y" * 540]
    lines = [dict(line_no=i, section_id=f"s{i}", text=t) for i, t in enumerate(text, 1)]
    args = (
        SimpleNamespace(zone_a_max_batch_bytes=1024),
        POLICY,
        lines,
        [dict(section_id=r["section_id"]) for r in lines],
        "v1",
        sha256("\n".join(text).encode()).hexdigest(),
        project,
    )
    calls, replies = MemoryCalls(), Gateway()
    replies.mode = "repair"
    knowledge = project == "knowledge_only"
    frozen = None
    if revision == "current":
        schema = migration.KnowledgeRepairWireV3 if knowledge else migration.Stage1RepairWireV3
        prompts = dict(
            migration._KNOWLEDGE_PROMPTS if knowledge else migration.PROMPTS,
            repair=migration._PATCH_PROMPTS[schema],
        )
    else:
        calls.repair_protocol = "replacement-v1"
        wire = _replacement_wire(revision)
        _, frozen = migration.prepare_plan(*args, legacy_replacement=True, replacement_wire=wire)
        prompts = migration._legacy_prompts(knowledge, wire)
    seen = set()

    class Capture(HttpPlatformDualModelClient):
        def _complete(self, stage, _base, _key, call_id, body, *_args, **_kwargs):
            packet = json.loads(body)
            assert sha256(body).hexdigest() == call_id
            kind = next(name for name in prompts if stage.startswith(name))
            system, user = packet["messages"]
            assert system == dict(role="system", content=prompts[kind])
            if revision == "original":
                assert "response_format" not in packet
            else:
                assert packet["response_format"] == {"type": "json_object"}
            seen.add(kind)
            return replies.call_semantic_stage(
                stage=stage, model=packet["model"], payload=json.loads(user["content"])
            )

    pieces, _, selected = migration.prepare_task_plan(*args, frozen_replacement_digest=frozen)
    migration.run_stage1_semantic_v3(
        calls,
        Capture(),
        POLICY,
        pieces,
        project,
        lines,
        [],
        version_id="v1",
        replacement_wire=selected,
    )
    assert seen == {"extract", "inventory", "audit", "repair", "cross_piece_audit"}


def test_issue_projection_is_idempotent_over_all_transition_classes():
    # Each branch depends only on the initial status, reason, protocol,
    # deferral and whether the list of links is empty.
    reasons = (
        semantic_reduce._CONFLICT,
        semantic_reduce._LIMIT,
        semantic_reduce._BUDGET,
        semantic_reduce._REVIEW,
        "UNRESOLVED_REFERENCE",
        LEAK,
        "other",
    )
    flags = (False, True)
    for status, reason, v2, deferred, populated in product(
        get_args(EvidenceStatus), reasons, flags, flags, flags
    ):
        links = [dict(status=status, reason="before", index=1)] if populated else []
        item = SimpleNamespace(status=status, rules=links)
        semantic_pipeline._apply_issue(item, reason, v2=v2, deferred=deferred)
        first = item.status, item.reason, [dict(link) for link in item.rules]
        semantic_pipeline._apply_issue(item, reason, v2=v2, deferred=deferred)
        assert (item.status, item.reason, item.rules) == first
        if reason == semantic_reduce._CONFLICT and populated:
            assert item.status == "CONFLICTED"
        if reason in (semantic_reduce._LIMIT, semantic_reduce._BUDGET):
            assert item.status == status and item.rules == links
