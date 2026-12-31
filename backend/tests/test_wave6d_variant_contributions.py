import pytest
from test_migration_mappings import CANDIDATE, binding, definition, plan_for
from test_sql_variant_integration import claim
from test_verified_variant_evidence import TEXT, build, receipt, sections, verified

from semantica_agent.modules.distillation.evidence_identity import semantic_fingerprint
from semantica_agent.modules.distillation.field_label_evidence import (
    resolve_public_field,
    verified_field_labels,
)
from semantica_agent.modules.distillation.filter_facts import make_filter_fact
from semantica_agent.modules.distillation.sql_variant_plan import document_variants
from semantica_agent.modules.distillation.verified_variant_evidence import (
    ContributionKind,
    DeliveryKind,
    contribution_owners,
    verified_contributions,
)

FORMULA = "SUM(sample_value)"
TABLE = "catalog.ds.samples"


def variants(*claims):
    parent = verified("formula", FORMULA)
    text = "\n".join([FORMULA, *(c.statement.assertion for c in claims)])
    return document_variants([parent, *claims], text, {}, {})[0][0]


@pytest.mark.parametrize("key", ["proposed_column", "proposed_columns", "verified_b_column_name"])
def test_direct_mapping_remains_independently_routable(key):
    peer = verified("definition", f"table: {TABLE}", 2)
    peer.mapping_evidence = [{key: ["sample_value"] if key.endswith("s") else "sample_value"}]
    candidate = variants(peer)
    assert peer not in candidate.claims
    assert not candidate.evidence.source_tables
    assert not verified_contributions(
        peer, document_text=f"{FORMULA}\n{peer.statement.assertion}", document_lines={}
    )


@pytest.mark.parametrize(
    "line, label",
    [
        ("| Signal level | `Sample_Value` |", "Signal level"),
        ("| Currency | `sample_value` |", "Currency"),
        ("| [采样强度](labels.md) | `sample_value` |", "采样强度"),
        ("| sample_value（注） | 采样强度 |", "采样强度"),
        ("| 采样强度 | sample_value，注 |", "采样强度"),
        (f"| — | {TABLE} | sample_value | Signal level | - |", "Signal level"),
        ("- Capture time: `sample_value`", "Capture time"),
        ("* 采样时刻为 `sample_value`", "采样时刻"),
        ("采样时刻是 `sample_value`", "采样时刻"),
        ("`sample_value` (Reading level)", "Reading level"),
        ("| `ds.samples.sample_value` | 观测强度 |", "观测强度"),
    ],
)
def test_declarations_preserve_label_and_origin(line, label):
    peer = verified("definition", line, 2)
    doc = f"{FORMULA}\n{line}"
    (item,) = verified_field_labels([peer], document_text=doc)
    assert (item.field, item.label) == ("sample_value", label)
    assert item.claim_fingerprint == semantic_fingerprint(peer.statement)
    assert item.spans == tuple(peer.spans())
    candidate = variants(peer)
    assert candidate.field_labels == (item,)
    assert peer in candidate.peers
    assert any(
        c.kind == ContributionKind.FIELD_LABEL
        and c.public_text == label
        and c.delivery == DeliveryKind.PRIVATE_BINDING_EVIDENCE
        for c in candidate.contributions
    )
    if TABLE in line:
        assert candidate.evidence.source_tables == [TABLE]
    if "time" in label:
        assert any(c.kind == ContributionKind.TIME_ROLE for c in candidate.contributions)


@pytest.mark.parametrize(
    "line",
    [
        "| sample_value | — |",
        "| sample_value | 该字段 |",
        "| sample_value | SAMPLE_VALUE |",
        "| sample_value | SUM(x) |",
        "| SUM(x) | 采样强度 |",
        "| sample_value，other_field | 采样强度 |",
        "| sample_value | other_field | 采样强度 |",
        "| sample_value | 采样强度 | 采样时刻 |",
        "| sample_value | raw |",
        "- 采样强度：`sample_value` + `other_field`",
        "| sample_value | private name |",
    ],
)
def test_ambiguous_or_private_labels_rejected(line):
    peer = verified("definition", line)
    assert not verified_field_labels([peer], document_text=line, restricted_identifiers={"private"})


def test_unverified_unrelated_or_modified_lines_cannot_supply_labels():
    line = "| sample_value | 采样强度 |"
    peer = verified("definition", line)
    assert not verified_field_labels([], document_text=line)
    assert not verified_field_labels([peer], document_text=line + "!")
    assert not verified_field_labels(
        [peer],
        document_text=line,
        document_lines={1: next(verified("definition", line, 2).spans())},
    )
    peer.sources[0].rules.clear()
    assert not verified_field_labels([peer], document_text=line)


def test_single_line_requires_both_field_and_label_in_claim():
    line = "| sample_value | 采样强度 |"
    for assertion in ("另一项说明", "sample_value", "采样强度", "other_sample_value 采样强度"):
        peer = verified("definition", assertion, raw=line)
        assert not verified_field_labels([peer], document_text=line)


@pytest.mark.parametrize("key", ["proposed_column", "proposed_columns", "verified_b_column_name"])
@pytest.mark.parametrize("label", ["Currency", "Region", "Status"])
def test_explicit_single_field_shapes(key, label):
    peer = verified("definition", label, object=label)
    peer.mapping_evidence = [{key: ["sample_value"] if key.endswith("s") else "sample_value"}]
    (item,) = verified_field_labels([peer], document_text=label)
    assert (item.label, item.field) == (label, "sample_value")


@pytest.mark.parametrize(
    "extra",
    [
        dict(proposed_columns=["sample_value", "sample_value"]),
        dict(verified_b_column_name="sample_value", verified_b_table_fqn="ds.other"),
        dict(verified_b_column_name="sample_value", verified_b_table_fqn="catB.ds.samples"),
        dict(proposed_column="other_value"),
    ],
)
def test_conflicting_linked_mappings_are_rejected(extra):
    peer = verified("definition", "采样强度", object="采样强度")
    peer.mapping_evidence = [dict(proposed_column="sample_value", proposed_table_ref=TABLE)]
    source = peer.sources[0]
    source.rules[0]["mention_ids"] = ["m"]
    source.mentions = [dict(mention_id="m", physical_candidates=[extra])]
    assert not verified_field_labels([peer], document_text="采样强度")


def test_table_suffix_cannot_bridge_catalogs_or_supply_missing_scope():
    tables = ["catA.ds.samples", "ds.samples", "catB.ds.samples"]
    rows = [f"| sample_value | {table} | 采样强度 |" for table in tables]
    peers = [verified("definition", line, i) for i, line in enumerate(rows, 2)]
    labels = verified_field_labels(peers, document_text="\n".join([FORMULA, *rows]))
    fact = make_filter_fact("sample_value = 3")
    assert resolve_public_field(fact, candidate=variants(), labels=labels[:1]) is None
    short = variants(verified("definition", "table: ds.samples", 2))
    assert resolve_public_field(fact, candidate=short, labels=labels) is None
    assert resolve_public_field(fact, candidate=short, labels=labels[:2])
    assert not variants(*peers).field_labels
    assert not variants(
        verified("definition", "table: ds.samples", 2),
        peers[1],
        verified("definition", rows[0], 4),
        verified("definition", rows[2], 5),
    ).field_labels


@pytest.mark.parametrize("legacy", [False, True])
def test_private_names_are_blocked_through_composition_and_resolution(legacy):
    line = "| sample_value | private name |"
    parent = claim(text=FORMULA, line=1) if legacy else verified("formula", FORMULA)
    peer = verified("definition", line, 2, target=parent.statement.target)
    doc = f"{FORMULA}\n{line}"
    labels = verified_field_labels([peer], document_text=doc)
    assert labels and not verified_field_labels(
        [peer], document_text=doc, restricted_identifiers={"private"}
    )
    (candidate,), _ = document_variants(
        [parent, peer], doc, {}, {}, restricted_identifiers={"private"}
    )
    assert not candidate.field_labels
    assert (
        resolve_public_field(
            make_filter_fact("sample_value = 3"),
            candidate=candidate,
            labels=labels,
            restricted_identifiers={"private"},
        )
        is None
    )


def test_candidate_identifiers_include_formula_and_peer_tables():
    for name in ("samples", "amount"):
        parent = verified("formula", "SUM(amount)")
        label = verified("definition", f"| other_value | {name} name |", 2)
        table = verified("definition", f"table: {TABLE}", 3)
        claims = [parent, label, table]
        doc = "\n".join(c.statement.assertion for c in claims)
        assert verified_field_labels([label], document_text=doc)
        (candidate,), _ = document_variants(claims, doc, {}, {})
        assert not candidate.field_labels
        assert all(r.kind != ContributionKind.FIELD_LABEL for r in candidate.contributions)


@pytest.mark.parametrize("heading", ["涉及字段", "α", "Fields"])
@pytest.mark.parametrize(
    "header,accepted", [("字段 | 来源表", True), ("α | β", False), ("字段 | 字段", False)]
)
def test_table_headers_have_identical_meaning_under_any_heading(heading, header, accepted):
    line = f"| sample_value | {TABLE} |"
    text = f"{FORMULA}\n## {heading}\n| {header} |\n| --- | --- |\n{line}"
    peer = verified("definition", line, 5)
    (candidate,), _ = document_variants([verified("formula", FORMULA), peer], text, {}, {})
    assert bool(candidate.evidence.source_tables) == accepted
    item = receipt(formula=FORMULA, formula_span=FORMULA, source_tables=[TABLE])
    parent = verified("formula", FORMULA, raw=text, items=[item])
    assert bool(document_variants([parent], text, {}, {})[0]) == accepted


@pytest.mark.parametrize("kind", ["filter", "boundary", "exception"])
def test_restrictions_do_not_become_private_declarations(kind):
    peer = verified(kind, "限已付款订单: `sample_value`", 2)
    candidate = variants(peer)
    assert candidate.contributions and not candidate.field_labels
    assert all(r.delivery != DeliveryKind.PRIVATE_BINDING_EVIDENCE for r in candidate.contributions)


@pytest.mark.parametrize(
    "extra", [dict(effective_to="2027-01-01"), dict(effective_from="2024-01-01")]
)
def test_dated_labels_are_not_absorbed(extra):
    peer = verified("definition", "| sample_value | 采样强度 |", 2, **extra)
    assert peer not in variants(peer).claims


def test_native_plan_keeps_explicit_binding_and_destination():
    owner = dict(target="金额", business_domain="机票")
    parent = verified("formula", "SUM(paid_cny)", **owner)
    table = verified("definition", f"table: {CANDIDATE['proposed_table_ref']}", 2, **owner)
    grain = verified("definition", "物理粒度为 order_no", 3, **owner)
    rule = definition().statement
    peer = verified(
        "definition",
        rule.assertion,
        4,
        target=rule.target,
        business_domain=rule.business_domain,
        object=rule.object,
        applicable_scope=rule.applicable_scope,
        unit=rule.unit,
        precision=rule.precision,
    )
    peer.mapping_evidence = [CANDIDATE]
    plan = plan_for(peer)
    plan.claims = [parent, table, grain, peer]
    plan.document_texts["a", "v1"] = "\n".join(c.statement.assertion for c in plan.claims)
    plan.build()
    assert parent.destination == "metric" and not parent.mapping_refs
    assert peer.destination == "rule"
    assert peer.mapping_refs == [binding(plan, peer)["ref"]]


@pytest.mark.parametrize(
    "kind,line,restriction",
    [
        ("filter", "限已付款订单: `o_price_gap_cny`", "限已付款订单"),
        ("definition", "| o_price_gap_cny（仅限已支付） | 价差 |", "仅限已支付"),
        ("definition", "| o_price_gap_cny（限已付款订单） | 价差 |", "限已付款订单"),
    ],
)
def test_native_plan_preserves_restriction_and_destination(kind, line, restriction):
    peer = verified(kind, line, len(TEXT.splitlines()) + 1)
    claims = sections() + [peer]
    plan = build(claims, TEXT + line)
    assert not peer.mapping_refs
    assert restriction in str(plan.docs)
    if kind == "filter":
        assert peer.destination == claims[0].destination == "pending_metrics"
        assert peer.ref == claims[0].ref
    else:
        assert peer.destination == "rule" and peer.ref != claims[0].ref


def test_explicit_column_can_supply_a_label_without_absorbing_mapping():
    peer = verified("definition", "采样强度", 2, object="采样强度")
    peer.mapping_evidence = [dict(proposed_column="Sample_Value", proposed_table_ref=TABLE)]
    doc = f"{FORMULA}\n采样强度"
    (item,) = verified_field_labels([peer], document_text=doc)
    assert (item.field, item.label, item.table) == ("sample_value", "采样强度", TABLE)
    assert peer not in variants(peer).claims
    peer.mapping_evidence[0]["physical_mapping_blocked"] = True
    assert not verified_field_labels([peer], document_text=doc)


def test_resolver_prefers_scoped_labels_merges_only_agreement():
    lines = [
        "| sample_value | 甲类 |",
        f"| sample_value | {TABLE} | 乙类 |",
        "| sample_value | ds.samples | 乙类 |",
        "| sample_value | ds.other | 丙类 |",
        "| sample_value | ds.samples | 丁类 |",
    ]
    peers = [verified("definition", line, i) for i, line in enumerate(lines, 1)]
    labels = verified_field_labels(peers, document_text="\n".join(lines))
    candidate = variants(verified("definition", f"table: {TABLE}", 2))
    fact = make_filter_fact("s.SAMPLE_VALUE = 3")
    item = resolve_public_field(fact, candidate=candidate, labels=labels[:4])
    assert item.label == "乙类" and [s.start_line for s in item.spans] == [2, 3]
    assert resolve_public_field(fact, candidate=candidate, labels=labels) is None
    assert resolve_public_field(fact, candidate=candidate, labels=labels[3:4]) is None


def test_competing_sources_and_owners_do_not_absorb():
    line = "| sample_value | ds.other | Signal level |"
    peer = verified("definition", line, 3)
    table = verified("definition", f"table: {TABLE}", 2)
    candidate = variants(table, peer)
    assert peer not in candidate.claims and not candidate.field_labels
    doc = f"{FORMULA}\n{table.statement.assertion}\n{line}"
    records = verified_contributions(peer, document_text=doc, document_lines={})
    assert records
    for item in records:
        assert not contribution_owners(item, peer, [candidate])
    parent = verified("formula", FORMULA)
    second = verified("formula", "AVG(x)", 2, target="第二项")
    candidates, ambiguous = document_variants(
        [parent, second, peer], f"{FORMULA}\nAVG(x)\n{line}", {}, {}
    )
    # The named first owner is unique, but generic declarations must block both.
    assert not ambiguous and peer in candidates[0].peers
    generic = verified("definition", line, 3, target="附注")
    candidates, ambiguous = document_variants(
        [parent, second, generic], f"{FORMULA}\nAVG(x)\n{line}", {}, {}
    )
    assert ambiguous == [generic] and all(c.ambiguous and not c.field_labels for c in candidates)


@pytest.mark.parametrize(
    "extra", [dict(conditions=["Only active samples"]), dict(exceptions=["未确认除外"])]
)
def test_binding_cannot_hide_business_qualifications(extra):
    peer = verified("definition", "| sample_value | Signal level |", 2, **extra)
    assert peer not in variants(peer).claims


def test_legacy_owner_accepts_verified_label_only():
    line = "| sample_value | 采样强度 |"
    parent = claim(text=FORMULA, line=1)
    peer = verified("definition", line, 2, target=parent.statement.target)
    doc = f"{FORMULA}\n{line}"
    (candidate,), _ = document_variants([parent, peer], doc, {}, {})
    assert candidate.field_labels[0].label == "采样强度"
    assert contribution_owners(candidate.contributions[0], peer, [candidate]) == (candidate,)
    (candidate,), _ = document_variants([parent], doc, {}, {})
    assert candidate.field_labels == candidate.contributions == ()


def test_header_independent_receipt_requires_matching_operand():
    for column in ("sample_value", "another_value"):
        doc = f"{FORMULA}\n| {column} | {TABLE} | — |"
        item = receipt(formula=FORMULA, formula_span=FORMULA, source_tables=[TABLE])
        parent = verified("formula", FORMULA, raw=doc, items=[item])
        candidates, _ = document_variants([parent], doc, {}, {})
        assert bool(candidates) == (column == "sample_value")


@pytest.mark.parametrize(
    "kind, line, expected",
    [
        ("filter", "sample_value > 3", ContributionKind.FILTER),
        ("exception", "Exclude provisional readings", ContributionKind.EXCEPTION),
    ],
)
def test_executable_obligations_are_never_private_metadata(kind, line, expected):
    peer = verified(kind, line, 2)
    (record,) = variants(peer).contributions
    assert record.kind == expected and record.delivery == DeliveryKind.EXECUTION_OBLIGATION
    assert record.spans == tuple(peer.spans()) and not record.public_text


def test_receipt_table_cannot_be_replaced_by_competing_declaration():
    doc = f"{FORMULA}\n## α\n- `{TABLE}`"
    item = receipt(formula=FORMULA, formula_span=FORMULA, source_tables=[TABLE])
    parent = verified("formula", FORMULA, raw=doc, items=[item])
    peer = verified("definition", "table: ds.other", 4)
    (candidate,), _ = document_variants([parent, peer], doc + "\ntable: ds.other", {}, {})
    assert candidate.evidence.source_tables == [TABLE]
    assert peer not in candidate.claims


def test_crossed_pairs_do_not_corroborate_headerless_declarations():
    line = f"| sample_value | {TABLE} | — |"
    peer = verified("definition", line, 2)
    source = peer.sources[0]
    source.rules[0]["mention_ids"] = ["m"]
    source.mentions = [
        dict(
            mention_id="m",
            physical_candidates=[
                dict(proposed_table_ref=TABLE, physical_column="unrelated"),
                dict(proposed_table_ref="ds.other", physical_column="sample_value"),
            ],
        )
    ]
    assert peer not in variants(peer).claims


def test_projected_description_is_not_absorbed_as_binding():
    line = "参见[附注](../p(2).md)。"
    peer = verified("definition", line, 2)
    (record,) = verified_contributions(peer, document_text=f"{FORMULA}\n{line}", document_lines={})
    assert record.kind == ContributionKind.DESCRIPTIVE
    assert record.delivery == DeliveryKind.TOPIC_PARAGRAPH and record.public_text == "参见附注。"
    assert peer not in variants(peer).claims


def test_sibling_source_column_blocks_matching_field_label():
    col = verified("definition", "- `private`", 2)
    label = verified("definition", "| sample_value | private name |", 3)
    doc = f"{FORMULA}\n- `private`\n| sample_value | private name |"
    labels = verified_field_labels([label], document_text=doc)
    assert labels
    (candidate,), _ = document_variants([verified("formula", FORMULA), col, label], doc, {}, {})
    assert not candidate.field_labels
    assert all(r.kind != ContributionKind.FIELD_LABEL for r in candidate.contributions)
    assert (
        resolve_public_field(
            make_filter_fact("sample_value = 3"), candidate=candidate, labels=labels
        )
        is None
    )


def test_filter_preserves_public_value_after_copula():
    line = "币种必须为USD"
    peer = verified("filter", line, len(TEXT.splitlines()) + 1)
    claims = sections() + [peer]
    plan = build(claims, TEXT + line)
    assert "适用条件为币种必须为USD。" in str(plan.docs)
    assert peer.destination == claims[0].destination == "pending_metrics"


@pytest.mark.parametrize(
    "source_line, grain_line, effective_to, expected_dest",
    [
        ("来源表 dm.dm_air_order_item_metrics_d", "物理粒度=item_num", None, "metric"),
        ("来源表=dm.dm_air_order_item_metrics_d", "物理粒度为 item_num", None, "metric"),
        ("来源表：dm.dm_air_order_item_metrics_d", "物理粒度为 item_num", None, "metric"),
        (
            "来源表：dm.dm_air_order_item_metrics_d",
            "物理粒度为 item_num",
            "2026-12-31",
            "pending_metrics",
        ),
    ],
)
def test_physical_declarations_with_assignment_and_dated_colon_survive(
    source_line, grain_line, effective_to, expected_dest
):
    from test_verified_variant_evidence import FORMULA as VFORMULA

    source_kwargs = dict(effective_to=effective_to) if effective_to else {}
    claims = [
        verified("formula", VFORMULA, 1),
        verified("definition", source_line, 2, target="来源", **source_kwargs),
        verified("definition", grain_line, 3, target="粒度"),
    ]
    text = f"{VFORMULA}\n{source_line}\n{grain_line}"
    plan = build(claims, text)
    assert claims[0].destination == expected_dest
    assert claims[1].destination == expected_dest
    assert claims[2].destination == expected_dest
    assert not plan.review_blockers


def test_field_declaration_with_inline_predicate_equals_is_not_absorbed():
    peer = verified("definition", "| o_price_gap_cny（status = 1） | 价差 |", 2)
    assert peer not in variants(peer).claims
