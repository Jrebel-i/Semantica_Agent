"""Settlement against a frozen document and a synthetic Zone B snapshot."""

import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_sql_variant_integration import FIELD_LABELS
from test_verified_variant_evidence import verified

from semantica_agent.modules.distillation import synthesis_draft as draft
from semantica_agent.modules.distillation.evidence_identity import Narrative, semantic_fingerprint
from semantica_agent.modules.distillation.feedback import digest
from semantica_agent.modules.distillation.migration_mappings import (
    BindingOutcome,
    MappingUnproven,
    assess_definition_binding,
)
from semantica_agent.modules.distillation.native_plan import (
    Claim,
    NativePlan,
    PlanBlocker,
    ReferenceResolution,
)
from semantica_agent.modules.distillation.sql_variant_admission import PinnedZoneBCatalog
from semantica_agent.modules.semantics.extensions import rule_has_expression
from semantica_agent.modules.semantics.native import parse_topic, validate_tree

PAIR = ("a", "v1")
TABLE = "catalog.ns.records"


def narrative(kind, text="Follow the sequence", line=1, target="Level", **extra):
    statement = Narrative(
        statement_type=kind,
        target=target,
        assertion=text,
        business_domain="Group",
        applicable_scope="全部",
        **extra,
    )
    anchor = dict(doc_id="a", version_id="v1", start_line=line, end_line=line)
    return Claim(statement, [SimpleNamespace(anchor=anchor)])


def item(kind, text, line=1, target="Level", business_domain="Group", **extra):
    return verified(
        kind,
        text,
        line,
        target=target,
        business_domain=business_domain,
        unit="不适用",
        object="Level",
        **extra,
    )


def batch(grain=(), *, labels=(), mapping=True, scope="全部", **changes):
    claims = []

    def add(kind, text, target="Total"):
        claims.append(item(kind, text, len(claims) + 1, target, applicable_scope=scope))

    add("formula", "SUM(raw_value)")
    add("definition", f"table: {TABLE}")
    if len(grain) == 1:
        add("definition", "grain: row_key")
    add("filter", "raw_level > 3")
    for label in labels:
        add("definition", f"{label}: `raw_level`")
    if mapping:
        add("definition", "Level describes a group", "Level")
        claims[-1].mapping_evidence = [
            dict(proposed_table_ref=TABLE, proposed_column="raw_level") | changes
        ]
    claims.append(narrative("process", line=len(claims) + 1))
    catalog = PinnedZoneBCatalog.from_tables(
        [dict(table_fqn=TABLE, columns=["raw_value", "raw_level", "row_key"], grain_candidates=[])],
        b_snapshot_ref="frozen",
    )
    table = catalog.tables[0].model_copy(update={"grain_candidates": grain})
    return NativePlan(
        {},
        claims,
        True,
        zone_b_catalog=catalog.model_copy(update={"tables": (table,)}),
        document_texts={PAIR: "\n".join(c.statement.assertion for c in claims)},
    )


@pytest.mark.parametrize("grain", [(("row_key",),), ()])
def test_settle_complete_or_missing_grain(grain):
    plan = batch(grain, labels=("Level",))
    plan.build()
    metric, *_, definition, process = plan.claims
    assert not plan.review_blockers
    assert (definition.destination, process.destination) == ("rule", "topic")
    assert not list(validate_tree(plan.docs, "warehouse"))
    layers = {path.split("/")[0] for path in plan.docs}
    assert any(p.startswith("knowledge/") and p.endswith(".md") for p in plan.docs)
    assert {a.kind for a in plan.assets.values()} >= {"concept", "rule"}
    if grain:
        assert layers == {"ontology", "semantic_models", "mappings", "knowledge"}
        assert metric.destination == "metric" and definition.mapping_refs[0] in plan.physical
    else:
        assert layers == {"ontology", "knowledge"}
        assert metric.destination == "pending_metrics" and not definition.mapping_refs
        assert not plan.physical and metric.delivered_facts[0].public_field == "Level"


@pytest.mark.parametrize("explicit", [True, False])
def test_verified_label_without_heading(explicit):
    plan = batch(labels=() if explicit else ("Reading",), mapping=explicit)
    plan.build()
    assert plan.claims[0].destination == "pending_metrics"
    assert plan.claims[0].delivered_facts[0].public_field == ("Level" if explicit else "Reading")


@pytest.mark.parametrize(
    "changes",
    [
        {"proposed_column": "unknown_col"},
        {"proposed_predicate": "missing > 0"},
        {"proposed_predicate": "raw_level > 0 OR 1=1"},
        {"proposed_predicate": "other.raw_level > 0"},
    ],
)
def test_pending_does_not_excuse_invalid_evidence(changes):
    assert_mapping_blocked(batch(labels=("Level",), **changes))


def assert_mapping_blocked(plan):
    with pytest.raises(PlanBlocker) as blocked:
        plan.build()
    assert blocked.value.code == "MAPPING_UNPROVEN"
    assert isinstance(blocked.value.__cause__, MappingUnproven)
    assert not plan.docs


def test_missing_metadata_decision_is_table_specific_and_leaves_docs_untouched():
    plan = batch(proposed_predicate="raw_level > 0")
    definition = plan.claims[-2]
    owner = {"name": "group", "ontology": [{"annotations": {"semantica": {"ref": "concept:g"}}}]}
    docs = {}
    for table, outcome in (
        ("catalog.other.records", BindingOutcome.REVIEW_REQUIRED),
        (TABLE.upper(), BindingOutcome.MISSING_METADATA),
    ):
        decision = assess_definition_binding(
            docs,
            plan.zone_b_catalog,
            plan._mapping_lines,
            definition,
            owner,
            "concept:g",
            pending_tables=(table,),
        )
        assert decision.outcome == outcome and not docs and decision.ref is None
    assert decision.reason_code == "B_GRAIN_MISSING"


def test_grainless_definition_needs_pending_variant():
    plan = batch()
    plan.claims = [plan.claims[-2]]
    assert_mapping_blocked(plan)


def test_ambiguous_grain_still_requires_review():
    assert_mapping_blocked(batch((("row_key",), ("raw_level",))))


@pytest.mark.parametrize("kind", ["filter", "exception", "boundary"])
@pytest.mark.parametrize("grain", [(), (("row_key",),)])
def test_explicit_mapping_stays_independent(kind, grain):
    plan = batch(grain, labels=("Level",))
    peer = item(kind, "Only visible values", len(plan.claims) + 1, "Total")
    peer.mapping_evidence = [dict(proposed_table_ref=TABLE, proposed_column="raw_value")]
    plan.claims.append(peer)
    plan.document_texts[PAIR] += "\n" + peer.statement.assertion
    plan.build()
    assert peer.destination == "rule" and not peer.unbound_evidence
    assert plan.claims[0].destination == "pending_metrics"


@pytest.mark.parametrize("grain", ["absent", "row_key、row_key", "row_key, "])
def test_missing_grain_cannot_hide_invalid_declaration(grain):
    plan = batch()
    definition = plan.claims[-2]
    definition.statement = definition.statement.model_copy(update={"grain": grain})
    owner = {"name": "group", "ontology": [{"annotations": {"semantica": {"ref": "concept:g"}}}]}
    decision = assess_definition_binding(
        {},
        plan.zone_b_catalog,
        plan._mapping_lines,
        definition,
        owner,
        "concept:g",
        pending_tables=(TABLE,),
    )
    assert decision.reason_code == "MAPPING_UNPROVEN"
    assert "定义中的粒度" in decision.message
    assert_mapping_blocked(plan)


@pytest.mark.parametrize(
    "conflict",
    [
        dict(filter_predicate="raw_level > 1"),
        dict(role_alias="other"),
        dict(fields=["rows.raw_value"]),
    ],
)
def test_missing_grain_cannot_hide_existing_binding_conflict(conflict):
    plan = batch()
    owner = {"name": "group", "ontology": [{"annotations": {"semantica": {"ref": "concept:g"}}}]}
    binding = dict(concept_ref="concept:g", fields=["rows.raw_level"], ref="binding:g") | conflict
    dataset = dict(
        name="rows", source=TABLE, fields=[dict(name="raw_level", expression=dict(sql="raw_level"))]
    )
    docs = {
        "semantic_models/m.yaml": dict(name="m", datasets=[dataset]),
        "mappings/m.yaml": dict(
            ontology_ref=dict(name="group"),
            semantic_model_ref=dict(name="m"),
            nonportable_extensions=[dict(data=dict(bindings=[binding]))],
        ),
    }
    before = deepcopy(docs)
    decision = assess_definition_binding(
        docs,
        plan.zone_b_catalog,
        plan._mapping_lines,
        plan.claims[-2],
        owner,
        "concept:g",
        pending_tables=(TABLE,),
    )
    assert docs == before
    assert decision.outcome == BindingOutcome.REVIEW_REQUIRED
    assert decision.reason_code == "MAPPING_AMBIGUOUS"


@pytest.mark.parametrize(
    "code", ["FIN-REV-001", "FIN-ORDER-FEE-001", "METRIC-ORDER-FEE-001", "UTF-8", "ISO-8601"]
)
def test_standard_codes_are_prose(code):
    assert not rule_has_expression(code)


@pytest.mark.parametrize(
    "expression",
    ["AMOUNT-TAX-1", "A-B-C", "A-B-C + 1", "ISO-8601 + 1", "FIN-REV-001 - 1", "AMOUNT-1", "a - 1"],
)
def test_codes_cannot_hide_arithmetic(expression):
    assert rule_has_expression(expression)


def test_restricted_labels_never_enter_candidate():
    plan = batch(labels=("Private name",), mapping=False)
    _, [(candidate, _, _)] = plan._plan_variants()
    assert [label.label for label in candidate.field_labels] == ["Private name"]
    plan.restricted_identifiers.add("private")
    _, [(candidate, _, _)] = plan._plan_variants()
    assert not candidate.field_labels


def test_conflicting_labels_override_legacy_fallback():
    plan = batch(labels=("Reading", "Level"), mapping=False)
    plan.document_texts[PAIR] += "\n" + FIELD_LABELS + "| raw_level | Value |\n"
    plan.build()
    assert plan.claims[0].blocker_code == "FILTER_FIELD_UNPROVEN"
    assert not plan.unbound_variant_refs and not plan.physical


def test_public_rule_and_topic_use_only_grounded_labels():
    description = "FIN-REV-001 [Label](./说明.md)"
    condition = "ISO-8601 [First](a.md)"
    exception = "UTF-8 [Second](./résumé.md)"
    raw = " ".join([description, condition, exception])
    rule = item("definition", description, raw=raw, conditions=[condition], exceptions=[exception])
    process = narrative("process", "See [Label](../../dir/中文文档.md)", 2)
    docs = {PAIR: raw + "\n" + process.statement.assertion}
    plan = NativePlan({}, [rule, process], True, document_texts=docs)
    plan.build()
    entry = plan.assets[rule.ref].payload
    assert rule.ref.endswith(digest(rule.statement.model_dump(exclude={"display_label"}))[:24])
    assert entry["description"] == "FIN-REV-001 Label"
    assert entry["conditions"] == ["ISO-8601 First"] and entry["exceptions"] == ["UTF-8 Second"]
    assert plan.assets[entry["concept_refs"][0]].payload["description"] == entry["description"]
    assert plan.assets[process.ref].payload["markdown"].endswith("See Label\n")
    assert ".md" not in str(entry)


@pytest.mark.parametrize(
    "text",
    [
        "a_zone/internal.md",
        "a - 1",
        "AMOUNT-1",
        "A-1",
        "amount-1",
        "a.b",
        "SUM(x)",
        "=",
        "revenue - cost",
    ],
)
def test_unsafe_rules_still_block(text):
    rule = item("definition", text)
    plan = NativePlan(
        {}, [rule], True, document_texts={PAIR: text}, restricted_identifiers={"Hidden"}
    )
    plan.build()
    assert plan.review_blockers and not plan.docs


@pytest.mark.parametrize("kind", ["definition", "process"])
@pytest.mark.parametrize(
    "text", ["zone-a/internal.md", "See ./说明.md", "[Value][Ref]", "[Value] (./说明.md)"]
)
def test_unlinked_prose_is_validated(kind, text):
    claim = item(kind, text) if kind == "definition" else narrative(kind, text)
    plan = NativePlan(
        {}, [claim], True, document_texts={PAIR: text}, restricted_identifiers={"Hidden"}
    )
    plan.build()
    assert plan.review_blockers and not plan.docs


@pytest.mark.parametrize(
    "changes",
    [
        dict(conditions=["See ./说明.md"]),
        dict(display_label="See ./说明.md"),
        dict(applicable_scope="See ./说明.md"),
    ],
)
def test_grounded_link_does_not_exempt_other_rule_fields(changes):
    text = "[Value](./说明.md)"
    rule = item("definition", text, **changes)
    plan = NativePlan(
        {}, [rule], True, document_texts={PAIR: text}, restricted_identifiers={"Hidden"}
    )
    plan.build()
    assert plan.review_blockers and not plan.docs


def test_disjoint_excerpts_do_not_ground_multiline_assertion():
    first, last = "[Value](./说明.md)", "Only visible values"
    rule = item("definition", first + "\n" + last, raw=first)
    rule.sources.extend(item("definition", last, 3).sources)
    plan = NativePlan({}, [rule], True, document_texts={PAIR: f"{first}\nExcluded\n{last}"})
    plan.build()
    assert plan.review_blockers and not plan.docs


@pytest.mark.parametrize("case", ["matching", "stale", "malformed", "invalid_anchor"])
def test_link_requires_valid_evidence_fingerprint(case):
    text = "[Value](./说明.md)"
    rule = item("definition", text, raw="Old" if case == "stale" else text)
    if case == "malformed":
        rule.sources[0].fingerprint = "invalid"
    if case == "invalid_anchor":
        rule.sources[0].anchor.pop("section_id")
    plan = NativePlan({}, [rule], True, document_texts={PAIR: text})
    plan.build()
    if case == "matching":
        assert plan.assets[rule.ref].payload["description"] == "Value"
    else:
        assert plan.review_blockers and not plan.docs


@pytest.mark.parametrize(
    "changes",
    [
        dict(business_domain="Other"),
        dict(applicable_scope="regional"),
        dict(effective_to="2024-12-31"),
    ],
)
def test_incompatible_explicit_label_cannot_prove_filter(changes):
    plan = batch(mapping=False)
    metric = plan.claims[0]
    plan.claims[0] = item(
        "formula", metric.statement.assertion, target="Total", effective_from="2025-01-01"
    )
    peer = item("boundary", "Level describes a group", len(plan.claims) + 1, **changes)
    peer.mapping_evidence = [dict(proposed_table_ref=TABLE, proposed_column="raw_level")]
    plan.claims.append(peer)
    plan.document_texts[PAIR] += "\n" + peer.statement.assertion
    plan.build()
    assert plan.claims[0].blocker_code == "FILTER_FIELD_UNPROVEN"


@pytest.mark.parametrize("label", ["[Label](./说明.md)", "./说明.md"])
def test_legacy_label_requires_public_projection(label):
    plan = batch(mapping=False)
    plan.document_texts[PAIR] += "\n" + FIELD_LABELS + f"| raw_level | {label} |\n"
    plan.build()
    metric = plan.claims[0]
    if label.startswith("["):
        assert metric.delivered_facts[0].public_field == "Label"
        assert "./说明.md" not in str(plan.docs)
    else:
        assert metric.blocker_code == "FILTER_FIELD_UNPROVEN"


@pytest.mark.parametrize("field", ["assertion", "conditions", "exceptions"])
@pytest.mark.parametrize("text", ["Hidden", "See ./说明.md", "[Value][Ref]", "[Value] (./说明.md)"])
def test_pending_metric_rejects_unpublishable_prose(field, text):
    plan = batch(mapping=False, labels=("Level",))
    formula = "SUM(raw_value)"
    raw = f"{formula}\n{text}"
    changes = {} if field == "assertion" else {field: [text]}
    metric = item(
        "formula",
        text if field == "assertion" else formula,
        target="Total",
        formula=formula,
        raw=raw,
        **changes,
    )
    plan.claims = [metric]
    plan.document_texts[PAIR] = raw
    plan.restricted_identifiers.add("Hidden")
    plan.build()
    assert metric.blocker_code == "PUBLIC_TEXT_UNSAFE" and not plan.docs


def test_pending_prose_and_scenario_use_their_own_sources():
    plan = batch()
    description = "Collect [Values](./说明.md)"
    exception = "Exclude [Others](../../dir/中文文档.md)"
    formula = "SUM(raw_value)"
    raw = f"{formula}\n{description}\n{exception}"
    metric = item(
        "formula", description, target="Total", formula=formula, raw=raw, exceptions=[exception]
    )
    scenario = narrative("scenario", "Use [Values](./guide.md)", 4, "View", metric_names=["Total"])
    plan.claims = [metric, scenario]
    plan.document_texts[PAIR] = raw + "\n" + scenario.statement.assertion
    plan.build()
    assert not plan.review_blockers
    assert plan.assets[metric.ref].payload["business_formula"] == "Collect Values"
    assert plan.assets[scenario.ref].payload["description"] == "Use Values"
    assert any("Exclude Others" in doc.get("markdown", "") for doc in plan.docs.values())


def test_same_span_companion_checks_offsets_and_reuses_idempotently():
    reference = narrative("reference")
    rule = item("definition", "Level describes a group")
    first = NativePlan({}, [reference, rule], True)
    assert first.build()
    assert (reference.destination, reference.ref) == ("reference", rule.ref)
    repeat_ref = narrative("reference")
    repeat_rule = item("definition", "Level describes a group")
    second = NativePlan(first.docs, [repeat_ref, repeat_rule], True)
    assert second.build() == []
    assert (repeat_ref.destination, repeat_ref.ref) == ("reference", rule.ref)

    disjoint_ref = narrative("reference")
    disjoint_ref.sources[0].anchor.update(start_offset=20, end_offset=40)
    disjoint_rule = item("definition", "Level describes a group")
    disjoint_rule.sources[0].anchor.update(start_offset=0, end_offset=10)
    with pytest.raises(PlanBlocker) as blocked:
        NativePlan(
            {},
            [disjoint_ref, disjoint_rule],
            True,
            document_texts={PAIR: "Level describes a group " + "x" * 30},
        ).build()
    assert blocked.value.code == "DEPENDENCY_AMBIGUOUS"


@pytest.mark.parametrize("frozen", [False, True])
def test_cached_text_only_grounds_links_when_document_is_absent(frozen):
    text = "METRIC-ORDER-FEE-001 [Label](./说明.md)"
    process = narrative("process", text)
    process.sources[0].text = text
    plan = NativePlan({}, [process], True, document_texts={PAIR: ""} if frozen else {})
    plan.build()
    if frozen:
        assert plan.review_blockers and not plan.docs
    else:
        assert plan.assets[process.ref].payload["markdown"].endswith("METRIC-ORDER-FEE-001 Label\n")


def test_link_outside_offset_cannot_ground_projection():
    text = "[Label](./说明.md)"
    rule = item("definition", text)
    anchor = dict(rule.sources[0].anchor, start_offset=0, end_offset=4)
    rule.sources = [SimpleNamespace(anchor=anchor, text=text)]
    plan = NativePlan({}, [rule], True, document_texts={PAIR: "Only " + text})
    plan.build()
    assert plan.review_blockers and not plan.docs


@pytest.mark.parametrize("published", [True, False])
def test_reference_to_process_topic(published):
    process, reference = narrative("process"), narrative("reference", line=2)
    before = NativePlan({}, [process], True)
    if published:
        before.build()
    plan = NativePlan(before.docs, [reference] if published else [reference, process], True)
    plan.build()
    assert (reference.destination, reference.ref) == ("reference", process.ref)


@pytest.mark.parametrize("published", [True, False])
def test_metric_topic_reference_must_match_scope(published):
    plan = batch(scope="regional", labels=("Level",), mapping=False)
    plan.claims[0] = item(
        "formula",
        "SUM(raw_value)",
        target="Total",
        applicable_scope="regional",
        exceptions=["Only visible values"],
    )
    reference = narrative("reference", line=9, target="Total")
    reference.statement = reference.statement.model_copy(update=dict(applicable_scope="different"))
    if published:
        plan.build()
        assert plan.assets[plan.claims[0].ref].payload["knowledge_refs"]
        plan = NativePlan(plan.docs, [reference], True)
    else:
        plan.claims.append(reference)
    with pytest.raises(PlanBlocker, match="引用专题不存在或不唯一"):
        plan.build()


def test_general_reference_cannot_use_narrower_companion():
    rule = item("definition", "Level describes a group", applicable_scope="regional")
    with pytest.raises(PlanBlocker, match="引用专题不存在或不唯一"):
        NativePlan({}, [rule, narrative("reference")], True).build()


def test_distinct_settled_companions_are_ambiguous():
    claims = [item("definition", "Level describes a group"), item("filter", "Only visible values")]
    plan = NativePlan({}, claims, True)
    plan.build()
    assert len({c.ref for c in claims}) == 2
    reference = narrative("reference")
    plan.claims.append(reference)
    assert plan._resolve_reference(reference)[0] == ReferenceResolution.AMBIGUOUS


@pytest.mark.parametrize("grain", [(), (("row_key",),)])
def test_metric_companion_routes_survive_approval_and_reuse(monkeypatch, grain):
    docs = {}
    for repeat in (False, True):
        source = batch(grain, labels=("Level",), mapping=False)
        reference = narrative("reference", target="Total")
        plan = NativePlan(
            docs,
            [*source.claims, reference],
            True,
            zone_b_catalog=source.zone_b_catalog,
            document_texts=source.document_texts,
        )
        plan.build()
        metric = plan.claims[0]
        assert metric.destination == (
            "reuse" if repeat else "metric" if grain else "pending_metrics"
        )
        assert (reference.destination, reference.ref) == ("reference", metric.ref)
        claims = {semantic_fingerprint(c.statement): c for c in (metric, reference)}
        rows = [
            SimpleNamespace(
                anchor=metric.sources[0].anchor,
                status="MERGED",
                mentions=[],
                fingerprint=metric.sources[0].fingerprint,
                rules=[dict(fingerprint=key, rule=c.statement.model_dump(mode="json"))],
            )
            for key, c in claims.items()
        ]
        db = Mock()
        db.scalars.return_value = rows
        db.get.return_value = SimpleNamespace(project_type="warehouse")
        runs = [SimpleNamespace(run_id="run", version=1)]
        monkeypatch.setattr(draft, "_record", Mock())
        draft._record_routes(db, runs, claims, "user", plan)
        origin, link = [row.rules[0] for row in rows]
        assert origin["delivered_facts"]
        assert origin["physical_identity" if grain else "unbound_identity"]
        items = [
            dict(c.sources[0].anchor, source_type="zone_a", target_ref=metric.ref)
            for c in source.claims
        ]
        db.scalar.return_value = SimpleNamespace(
            evidence_items_json=json.dumps(items), evidence_refs_json="[]", b_snapshot_ref="frozen"
        )
        proposal = SimpleNamespace(project_id="demo", proposal_id="p", current_revision=1)
        baseline = {p: SimpleNamespace(structured_doc=d) for p, d in plan.docs.items()}
        topics = [b.model_dump() for b in plan.bindings]
        monkeypatch.setattr(draft, "_load_baseline_file_records", Mock(return_value=baseline))
        monkeypatch.setattr(
            draft, "verify_review_evidence", Mock(return_value=dict(topic_evidence=topics))
        )
        monkeypatch.setattr(draft, "publication_closed", Mock(return_value=True))
        monkeypatch.setattr(draft, "reviewed_files", Mock(return_value=([],)))
        monkeypatch.setattr(
            draft, "analyze", Mock(return_value={metric.ref: SimpleNamespace(sql_eligible=True)})
        )
        draft.check_routes(db, proposal, runs)
        assert not {"note_identities", "delivered_facts", "unbound_variant"} & link.keys()
        link["asset_identity"] = "changed"
        with pytest.raises(draft.AppError):
            draft.check_routes(db, proposal, runs)
        docs = plan.docs


@pytest.mark.parametrize("case", ["absent", "ambiguous", "different_span"])
def test_reference_requires_one_proven_destination(case):
    docs = {}
    claims = [narrative("reference")]
    if case == "ambiguous":
        for path in ("knowledge/group/a.md", "knowledge/group/b.md"):
            docs[path] = parse_topic(path, "# Level\n\nDetails\n")
    if case != "absent":
        line = 2 if case == "different_span" else 1
        claims.append(item("definition", "Level describes a group", line))
    plan = NativePlan(docs, claims, True)
    expected = ReferenceResolution.AMBIGUOUS if docs else ReferenceResolution.ABSENT
    assert plan._resolve_reference(claims[0])[0] == expected
    with pytest.raises(PlanBlocker) as blocked:
        plan.build()
    assert blocked.value.code == "DEPENDENCY_AMBIGUOUS"


def test_missing_grain_still_blocks_existing_logical_field_collision():
    plan = batch(labels=("Level",))
    definition = plan.claims[-2]
    owner = {"name": "group", "ontology": [{"annotations": {"semantica": {"ref": "concept:g"}}}]}
    docs = {
        "semantic_models/existing.semantic_model.yaml": {
            "version": "0.3.0.dev0",
            "name": "existing",
            "datasets": [
                {
                    "name": "ds",
                    "source": TABLE,
                    "fields": [{"name": "raw_level", "expression": {"sql": "raw_value"}}],
                    "metrics": [],
                }
            ],
        }
    }
    decision = assess_definition_binding(
        docs,
        plan.zone_b_catalog,
        plan._mapping_lines,
        definition,
        owner,
        "concept:g",
        pending_tables=(TABLE,),
    )
    assert decision.outcome == BindingOutcome.REVIEW_REQUIRED
    assert decision.reason_code == "MAPPING_AMBIGUOUS"


def test_display_names_reject_restricted_tokens_and_markdown_paths():
    for bad_name in ("See ./说明.md", "zone-a/internal.md"):
        rule = item("definition", "Clean description", target=bad_name, display_label=bad_name)
        process = narrative("process", "Clean step", target=bad_name, display_label=bad_name)
        for claim in (rule, process):
            plan = NativePlan({}, [claim], True, restricted_identifiers={"raw_value"})
            plan.build()
            assert plan.review_blockers and not plan.docs

    for bad_name in ("raw_value", "See ./说明.md"):
        pending = batch(labels=("Level",), mapping=False)
        pending.claims[0].statement = pending.claims[0].statement.model_copy(
            update=dict(target="Total", display_label=bad_name)
        )
        pending.restricted_identifiers.add("raw_value")
        pending.build()
        assert pending.claims[0].blocker_code == "PUBLIC_TEXT_UNSAFE"
        assert not pending.unbound_variant_refs and bad_name not in str(pending.docs)


def test_legacy_field_label_fallback_enforces_safe_label_hygiene():
    plan = batch(labels=(), mapping=False)
    plan.document_texts[PAIR] += "\n" + FIELD_LABELS + "| raw_level | raw_value_name |\n"
    plan.build()
    assert plan.claims[0].blocker_code == "FILTER_FIELD_UNPROVEN"
    assert not plan.unbound_variant_refs and not plan.physical
