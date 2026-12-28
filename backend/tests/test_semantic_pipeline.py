"""Run the S16 pipeline through a real S04 publication, with local model responses."""

import json

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_document_snapshots import confirm, stage
from test_document_snapshots import kb as kb
from test_evidence_sources import scope

from semantica_agent.modules.distillation import evidence_ledger as ledger
from semantica_agent.modules.distillation.semantic_pipeline import analyze


def prepare(kb, count=1, unresolved=False, tails=None):
    client, settings = kb
    fake = client.app.state.zone_a_migration_client
    generate = fake.generate_structured_candidates

    def candidates(**kw):
        data = generate(**kw)
        mention = data["mentions"][0]
        if not unresolved:
            mention["unresolved_terms"] = []
        mention["end_line"] = 2
        mention["summary_claim"] = next(
            line["text"] for line in kw["lines"] if line["line_no"] == 2
        )
        return data

    fake.generate_structured_candidates = candidates
    for i in range(count):
        confirm(client, settings, stage(client, tails[i] if tails else "", filename=f"rules{i}.md"))
    params = scope(client)
    run = ledger.discover(**params, target="有效订单", task_id="task")
    return params["engine"], settings, run


def reply(payload):
    defs = []
    coverage = []
    for i, source in enumerate(payload["sources"]):
        text = source["text"]
        rule = dict(
            target="有效订单",
            business_domain="机票",
            applicable_scope="运营订单",
            object="订单",
            effective_from=None,
            effective_to=None,
            statement_type="definition",
            assertion=text,
            formula=None,
            unit="不适用",
            precision="不适用",
            grain="不适用",
            conditions=[],
            exceptions=["非测试单"] + (["不含税"] if "不含税" in text else []),
        )
        defs.append(dict(id=f"r{i}", source_id=source["id"], quote=text, rule=rule))
        coverage.append(dict(source_id=source["id"], rule_ids=[f"r{i}"]))
    return dict(
        core_definitions=defs,
        formulas_and_grains=[],
        filters_and_exclusions=[],
        exceptions_and_boundaries=[],
        intra_batch_conflicts=[],
        unresolved_subterms=[],
        source_coverage=coverage,
    )


class Local:
    def __init__(self):
        self.requests = []

    def complete(self, **kwargs):
        body = json.loads(kwargs["request"])
        payload = json.loads(body["messages"][1]["content"])
        assert kwargs["api_key"] and kwargs["api_key"].encode() not in kwargs["request"]
        self.requests.append((body["model"], payload))
        return reply(payload)


def test_comparison_ids_in_both_extraction_requests():
    from types import SimpleNamespace

    from semantica_agent.modules.distillation.semantic_batches import plan
    from semantica_agent.request_budget import ModelBudget

    models = [
        SimpleNamespace(model=name, window=ModelBudget(window=32768, output=4096, margin=512))
        for name in ("generate", "verify")
    ]
    row = dict(
        text="| 只过滤样本甲 | 仅计入样本乙 |",
        anchor={},
        mentions=[],
        _source_titles=["private"],
        _variant_title="private",
        _next_line="private",
    )
    sources = [
        dict(row, id="a", table_header="| 错误做法 | 正确做法 |"),
        dict(row, id="b", table_header="| 做法甲 | 做法乙 |"),
        dict(row, id="c"),
    ]
    (packed,) = plan("样本", sources, models)
    for request in (packed.generate, packed.verify):
        system, user = json.loads(request)["messages"]
        payload = json.loads(user["content"])
        assert payload["comparison_source_ids"] == ["a"]
        assert "comparison_source_ids" in system["content"]
        assert all(set(item) == {"id", "anchor", "text", "mentions"} for item in payload["sources"])
        assert b"private" not in request


def test_same_source_links_only_the_matching_statement_type(kb):
    client, settings = kb
    fake = client.app.state.zone_a_migration_client
    generate = fake.generate_structured_candidates

    def candidates(**kwargs):
        data = generate(**kwargs)
        item = data["mentions"][0]
        item.update(
            end_line=2,
            statement_type="definition",
            summary_claim="有效订单需已出票且非测试单",
            unresolved_terms=[],
        )
        data["mentions"].append(
            dict(item, statement_type="filter", summary_claim="有效订单非测试单")
        )
        return data

    class TwoRules(Local):
        def complete(self, **kwargs):
            result = super().complete(**kwargs)
            claim = result["core_definitions"][0]
            result["filters_and_exclusions"].append(
                dict(claim, id="filter", rule=dict(claim["rule"], statement_type="filter"))
            )
            result["source_coverage"][0]["rule_ids"].append("filter")
            return result

    fake.generate_structured_candidates = candidates
    confirm(client, settings, stage(client))
    params = scope(client)
    run = ledger.discover(**params, target="有效订单", task_id="task")
    result = analyze(params["engine"], settings, run.run_id, client=TwoRules())
    assert result.phase == "merged"
    with Session(params["engine"]) as db:
        evidence = db.scalar(select(ledger.Evidence).filter_by(run_id=run.run_id))
        assert len(evidence.rules) == len(evidence.mentions) == 2
        assert {r["rule"]["statement_type"]: r["mention_ids"] for r in evidence.rules} == {
            m["statement_type"]: [m["mention_id"]] for m in evidence.mentions
        }


@pytest.mark.parametrize(
    "change", [dict(target="其他"), dict(object="G1"), dict(conditions=["group_code = 'G1'"])]
)
def test_independent_filter_read_must_agree_on_target_object_and_qualifiers(change):
    from test_semantic_extract import FILTER_CELLS, TARGET, filter_batch

    from semantica_agent.modules.distillation.semantic_batches import Batch
    from semantica_agent.modules.distillation.semantic_pipeline import _extract

    source, answer = filter_batch(FILTER_CELLS)
    batch = Batch([source], b"map", b"verify")
    verified, issues = _extract(batch, TARGET, lambda stage, request: answer)
    assert verified[source["id"]] and not issues
    other = filter_batch(FILTER_CELLS, **change)[1]
    verified, issues = _extract(
        batch, TARGET, lambda stage, request: answer if stage == "map" else other
    )
    assert not verified and issues[source["id"]]


def test_independent_extract_and_native_plan_block_unicode_multiline_and_omitted_qualifiers():
    from test_semantic_extract import TARGET, filter_batch, formula_batch

    from semantica_agent.modules.distillation.evidence_identity import Rule
    from semantica_agent.modules.distillation.native_plan import Claim, NativePlan
    from semantica_agent.modules.distillation.semantic_batches import Batch
    from semantica_agent.modules.distillation.semantic_pipeline import _extract

    def eligible_docs():
        import yaml
        from native_adp_helpers import MODEL, native_files

        docs = {f["file_path"]: yaml.safe_load(f["yaml_content"]) for f in native_files()}
        ds = docs[MODEL]["datasets"][0]
        ds["fields"].append({"name": "amount", "type": "DOUBLE", "expression": {"sql": "amount"}})
        ds.setdefault(
            "nonportable_extensions", [{"vendor_name": "SEMANTICA", "data": {"schema_version": 1}}]
        )[0]["data"]["grain"] = ["按订单"]
        return docs

    def unbounded_formula(text, **changes):
        src, ans = formula_batch(text, effective_from=None, effective_to=None, **changes)
        src["mentions"][0]["effective_from"] = None
        src["mentions"][0]["effective_to"] = None
        return src, ans

    # Precision has source evidence but is not compiled into executable SQL.
    from types import SimpleNamespace

    def pending(source, statement):
        claim = Claim(statement, [SimpleNamespace(anchor=source["anchor"])])
        plan = NativePlan(eligible_docs(), [claim], warehouse=True)
        assert plan.build() and claim.destination == "pending_metrics"
        assert not plan.physical and plan.assets[claim.ref].payload["knowledge_refs"]
        return claim.reason

    src_ok, ans_ok = unbounded_formula(
        "有效订单 = SUM(amount)\n单位元，按订单，精度2",
        formula="有效订单 = SUM(amount)",
        unit="元",
        grain="按订单",
        precision="2",
    )
    verified, issues = _extract(Batch([src_ok], b"m", b"v"), TARGET, lambda s, r: ans_ok)
    assert verified[src_ok["id"]] and not issues
    assert "精度" in pending(src_ok, verified[src_ok["id"]][0])

    # P1-1: Unicode whitespace, invisible format chars, and fullwidth aggregates fail closed.
    for expr in (
        "SUM\u00a0(amount)",
        "SUM\u00a0(a,b)",
        "SUM（a,b）",
        "SUM\u200b(amount)",
        "SUM\ufeff(amount)",
        "SUM\u2060(amount)",
    ):
        src, ans = unbounded_formula(f"{TARGET} = {expr}")
        verified, issues = _extract(Batch([src], b"m", b"v"), TARGET, lambda s, r, a=ans: a)
        assert not verified and issues[src["id"]], expr
        rule = Rule(**ans["formulas_and_grains"][0]["rule"])
        plan = NativePlan(eligible_docs(), [Claim(rule)], warehouse=True)
        assert not plan.build() and not plan.physical, expr
        assert plan.review_blockers[0]["code"] == "FORMULA_REJECTED", expr

    # P1-2: Multiline & comma SQL continuations never reach NativePlan.formal().
    for text in (
        "有效订单 = SUM(amount)\n/ COUNT(id)，单位元，按订单，精度2",
        "有效订单 = SUM(amount)\ntotal FROM orders，单位元，按订单，精度2",
        "有效订单 = SUM(amount)\n| cost，单位元，按订单，精度2",
        "有效订单 = SUM(amount)\n\u200b- cost，单位元，按订单，精度2",
        "有效订单 = SUM(amount)\n\ufeff- cost，单位元，按订单，精度2",
        "有效订单 = SUM(amount)\n\u2060- cost，单位元，按订单，精度2",
        "有效订单 = SUM(amount),\ncost FROM orders，单位元，按订单，精度2",
        "有效订单 = SUM(amount),\ncost\u200b FROM orders，单位元，按订单，精度2",
        "有效订单 = SUM(amount),\n0 AS cost FROM orders，单位元，按订单，精度2",
        "有效订单 = SUM(amount)\n－ cost，单位元，按订单，精度2",
        "有效订单 = SUM(amount)\ntotal FROM orders AS o WHERE o.paid，单位元，按订单，精度2",
        "有效订单 = SUM(amount)\ntotal FROM `orders` WHERE paid，单位元，按订单，精度2",
        "有效订单 = SUM(amount),\ncost AS c FROM orders WHERE paid，单位元，按订单，精度2",
        "有效订单 = SUM(amount),\n0 cost FROM orders，单位元，按订单，精度2",
        "有效订单 = SUM(amount)\ntotal FROM orders WHERE\npaid，单位元，按订单，精度2",
        "有效订单 = SUM(amount)\ntotal FROM `订单` WHERE paid，单位元，按订单，精度2",
        "有效订单 = SUM(amount),\ncost FROM 订单 WHERE paid，单位元，按订单，精度2",
        "有效订单 = SUM(amount)\ntotal FROM 订单 WHERE (\n"
        + " AND\n".join(f"flag{i}" for i in range(7))
        + "\n)\n单位元，按订单，精度2",
    ):
        src_ml, ans_ml = unbounded_formula(
            text,
            formula="有效订单 = SUM(amount)",
            unit="元",
            grain="按订单",
            precision="2",
        )
        verified, issues = _extract(Batch([src_ml], b"m", b"v"), TARGET, lambda s, r, a=ans_ml: a)
        assert not verified and issues[src_ml["id"]], text

    # P1-3: Non-table prose restrictions cannot be dropped to produce unrestricted formal metrics.
    for restriction in (
        "仅统计已付款",
        "必须为会员",
        "限会员",
        "每人限一次",
        "适用范围为已付款订单",
        "members only",
        "仅统计已付款且已发货",
        "仅统计已付款，且已发货",
        "only include orders from paying members",
        "only when payment succeeded",
        "orders from paying members only",
        "orders from members only",
        "only from paying members",
    ):
        text = f"有效订单 = SUM(amount)\n{restriction}，单位元，按订单，精度2"
        for precision in ("2", restriction):
            src_omit, ans_omit = unbounded_formula(
                text,
                formula="有效订单 = SUM(amount)",
                unit="元",
                grain="按订单",
                precision=precision,
                conditions=[],
            )
            verified, issues = _extract(
                Batch([src_omit], b"m", b"v"), TARGET, lambda s, r, a=ans_omit: a
            )
            assert not verified and issues[src_omit["id"]], (restriction, precision)
        src_keep, ans_keep = unbounded_formula(
            text,
            formula="有效订单 = SUM(amount)",
            unit="元",
            grain="按订单",
            precision="2",
            conditions=[restriction],
        )
        verified, issues = _extract(
            Batch([src_keep], b"m", b"v"), TARGET, lambda s, r, a=ans_keep: a
        )
        assert verified[src_keep["id"]] and not issues, restriction
        assert "强制条件" in pending(src_keep, verified[src_keep["id"]][0])

    # P1-2: Triple-backtick inline restrictions cannot be dropped as code fence delimiters.
    src_tick, ans_tick = unbounded_formula(
        "有效订单 = SUM(amount)，单位元，按订单，精度2，```仅统计已付款```。",
        formula="有效订单 = SUM(amount)",
        unit="元",
        grain="按订单",
        precision="2",
        conditions=[],
    )
    verified, issues = _extract(Batch([src_tick], b"m", b"v"), TARGET, lambda s, r: ans_tick)
    assert not verified and issues[src_tick["id"]]

    # P1-3: Markdown QUALIFIERS cells must be kept verbatim in independent extract.
    cells = ["group_code = 'G1'", "至少90%"]
    src_q, ans_full = filter_batch(cells, conditions=cells, unit="%")
    verified, issues = _extract(Batch([src_q], b"m", b"v"), TARGET, lambda s, r: ans_full)
    assert verified[src_q["id"]] and not issues
    _, ans_omit = filter_batch(cells, conditions=[cells[0]], unit="%")
    verified, issues = _extract(Batch([src_q], b"m", b"v"), TARGET, lambda s, r: ans_omit)
    assert not verified and issues[src_q["id"]]


def test_two_independent_extractions_merge_exact_rules(kb):
    engine, settings, run = prepare(kb, 2)
    client = Local()
    result = analyze(engine, settings, run.run_id, client=client)
    assert [m for m, _ in client.requests] == ["qwen-plus", "qwen-max"]
    assert client.requests[0][1] == client.requests[1][1]
    assert result.phase == "merged" and not result.blocker
    with Session(engine) as db:
        counts = ledger.coverage(db, run.run_id)
        assert counts["unique_rules"] == 1 and counts["merged"] == 2
        assert db.get(ledger.Run, run.run_id).proposal_id is None


@pytest.mark.parametrize("mode", ["missing", "disagree", "large", "unresolved"])
def test_incomplete_input_never_publishes_a_candidate(kb, mode):
    engine, settings, run = prepare(kb, unresolved=mode == "unresolved")

    class Bad(Local):
        def complete(self, **kw):
            answer = super().complete(**kw)
            if mode == "missing":
                answer["source_coverage"] = []
            elif mode == "disagree" and kw["model"] == "qwen-max":
                answer["core_definitions"][0]["rule"]["object"] = "有效订单"
            elif mode == "large":
                answer["extra"] = "a" * 9000
            return answer

    result = analyze(engine, settings, run.run_id, client=Bad())
    assert result.phase == "blocked" and result.blocker
    with Session(engine) as db:
        assert not ledger.coverage(db, run.run_id)["merged"]
        assert not db.get(ledger.Run, run.run_id).proposal_id
        assert db.scalar(select(ledger.Evidence)).reason


@pytest.mark.parametrize("mode", ["split", "tax", "tiny", "invalidated"])
def test_verifier_limits_and_cross_batch_review(kb, mode):
    tails = ["含税。", "不含税。"] if mode == "tax" else None
    engine, settings, run = prepare(kb, 2, tails=tails)
    limits = settings.platform_model_budgets
    current = limits["qwen-max"]
    limits["qwen-max"] = current.model_copy(update=dict(output=100 if mode == "tiny" else 1350))

    class Probe(Local):
        def complete(self, **kw):
            answer = super().complete(**kw)
            if mode == "invalidated":
                limits["qwen-max"] = current
            return answer

    client = Probe()
    result = analyze(engine, settings, run.run_id, client=client)
    assert len(client.requests) == {"tiny": 0, "invalidated": 1}.get(mode, 4)
    assert all(len(payload["sources"]) == 1 for _, payload in client.requests)
    assert result.phase == ("merged" if mode == "split" else "blocked")
    with Session(engine) as db:
        items = list(db.scalars(select(ledger.Evidence)))
        assert len(items) == 2
        if mode == "tax":
            assert {i.status for i in items} == {"CONFLICTED"}
        if mode == "split":
            assert ledger.coverage(db, run.run_id)["merged"] == 2


def test_conflict_in_one_window_keeps_both_sides(kb):
    engine, settings, run = prepare(kb, 2, tails=["含税。", "不含税。"])
    client = Local()
    result = analyze(engine, settings, run.run_id, client=client)
    assert len(client.requests) == 2
    assert result.phase == "blocked"
    with Session(engine) as db:
        items = list(db.scalars(select(ledger.Evidence)))
        assert len(items) == 2
        assert all(i.status == "CONFLICTED" and i.rules for i in items)


def test_disable_thinking_propagates_to_synthesis_requests_and_config(kb):
    from semantica_agent.modules.distillation import semantic_batches, synthesis_records

    engine, settings, run = prepare(kb, 1)
    default_models = semantic_batches.platform(engine, settings)
    assert all(
        "disable_thinking" not in m
        for m in synthesis_records.configuration(default_models)["models"]
    )

    settings.zone_a_disable_thinking_models = {"qwen-max"}
    disabled_models = semantic_batches.platform(engine, settings)
    assert [m.disable_thinking for m in disabled_models] == [False, True]
    cfg = synthesis_records.configuration(disabled_models)
    assert cfg["models"][0].get("disable_thinking") is None
    assert cfg["models"][1]["disable_thinking"] is True

    envelopes = []

    class Capture(Local):
        def complete(self, **kw):
            envelopes.append(json.loads(kw["request"]))
            return super().complete(**kw)

    result = analyze(engine, settings, run.run_id, client=Capture())
    assert result.phase == "merged"
    assert len(envelopes) == 2
    assert "thinking" not in envelopes[0]
    assert envelopes[1]["thinking"] == {"type": "disabled"}


def test_stage2_prompt_routes_boundaries_and_forbids_extra_fields_without_legacy_contract_terms():
    from semantica_agent.modules.distillation.semantic_extract import MAP_SYSTEM

    assert "exceptions_and_boundaries 放 exception、boundary" in MAP_SYSTEM
    assert "exception 与 boundary 严禁放入 core_definitions" in MAP_SYSTEM
    assert "source_ranking" not in MAP_SYSTEM
    assert "field_source" not in MAP_SYSTEM
    assert "table_reference" not in MAP_SYSTEM
    assert "即使值为 null 也不允许" in MAP_SYSTEM
    assert "无关填“不适用”" in MAP_SYSTEM
    assert "source_coverage 每个输入一项 {source_id,rule_ids}" in MAP_SYSTEM


@pytest.mark.parametrize(
    ("text", "mapped", "verified", "expected"),
    [
        ("- 依赖字段: `zx`\n- 时间过滤: 继承外层 WHERE 的时间范围条件", None, "zx", "zx"),
        ("数据范围 = 样本甲的共同基础范围", "数据范围", "数据范围", "数据范围"),
        ("数据范围 = 样本甲的共同基础范围", None, "数据范围", None),
        ("- 依赖字段: `zx`\n- 依赖字段: `zy`", None, "zx", None),
        ("- 依赖字段: `zx`", None, "z", None),
    ],
)
def test_dependency_and_property_subject_agreement(text, mapped, verified, expected):
    from test_semantic_extract import TARGET, batch, claim, source

    from semantica_agent.modules.distillation.semantic_batches import Batch
    from semantica_agent.modules.distillation.semantic_pipeline import _extract

    s = source(text, statement_type="definition", normalized_term=TARGET)
    rules, issues = _extract(
        Batch([s], b"map", b"verify"),
        TARGET,
        lambda stage, _: batch(
            claim(s, object=(mapped or TARGET) if stage == "map" else verified, exceptions=[])
        ),
    )
    if expected:
        assert not issues and rules[s["id"]][0].object == expected
    else:
        assert issues


def test_stage2_agreement_canonicalizes_table_whole_cell_and_safe_split():
    from test_semantic_extract import TARGET, filter_batch

    from semantica_agent.modules.distillation.semantic_batches import Batch
    from semantica_agent.modules.distillation.semantic_pipeline import _extract

    cell = "group_code = 'G1',不能归属到方案B"
    source, split_answer = filter_batch(
        [cell],
        conditions=["group_code = 'G1'"],
        exceptions=["不能归属到方案B"],
        unit="不适用",
    )
    whole_answer = filter_batch([cell], conditions=[], exceptions=[cell], unit="不适用")[1]
    verified, issues = _extract(
        Batch([source], b"map", b"verify"),
        TARGET,
        lambda stage, request: split_answer if stage == "map" else whole_answer,
    )
    assert not issues
    rule = verified[source["id"]][0]
    assert rule.conditions == []
    assert rule.exceptions == [cell]


def test_stage2_agreement_key_keeps_all_strict_rule_dimensions():
    from test_semantic_extract import FILTER_CELLS, filter_batch

    from semantica_agent.modules.distillation.evidence_identity import Rule
    from semantica_agent.modules.distillation.semantic_extract import stage2_agreement_key

    source, answer = filter_batch(FILTER_CELLS)
    rule = Rule(**answer["filters_and_exclusions"][0]["rule"])
    base = stage2_agreement_key(source, rule)
    for field, value in (
        ("target", "指标X"),
        ("business_domain", "业务域"),
        ("applicable_scope", "其他范围"),
        ("effective_from", "2026-01-01"),
        ("effective_to", "2026-12-31"),
        ("statement_type", "enum"),
        ("assertion", "其他原文"),
        ("formula", "指标X=SUM(amount)"),
        ("unit", "元"),
        ("precision", "2"),
        ("grain", "按日"),
    ):
        changed = rule.model_copy(update={field: value})
        assert stage2_agreement_key(source, changed) != base
