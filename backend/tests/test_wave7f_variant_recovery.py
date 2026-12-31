"""Physical claims keep their original receipts and require independent attribution."""

import pytest
from test_verified_variant_evidence import TABLE, build, receipt, verified

from semantica_agent.modules.distillation.evidence_identity import evidence_fingerprint
from semantica_agent.modules.distillation.field_label_evidence import verified_field_labels
from semantica_agent.modules.distillation.sql_variant_plan import document_variants


@pytest.mark.parametrize("reverse", [True, False])
def test_corroborating_receipts_keep_every_original_span(reverse):
    spans = ["SUM(x)", "`SUM(x)`", "Formula: SUM(x)"]
    text = "\n".join(spans)
    claims = [
        verified(
            "formula",
            "SUM(x)",
            n,
            raw=span,
            items=[receipt(formula="SUM(x)", formula_span=span, candidate_id=f"f{n}")],
        )
        for n, span in enumerate(spans, 1)
    ]
    parent = claims[0]
    parent.sources = [c.sources[0] for c in claims]
    if reverse:
        parent.sources.reverse()
    (variant,), ambiguous = document_variants([parent], text, {}, {})
    assert not ambiguous and not variant.ambiguous
    assert variant.evidence.formula == "SUM(x)"
    assert sorted(
        (s.anchor["start_line"], s.rules[0]["physical_evidence"][0]["formula_span"])
        for s in variant.claim.sources
    ) == list(enumerate(spans, 1))


FIRST = "SUM(o_price_gap_cny)"
SECOND = "AVG(c2u_bank_rate)"
PAID = "order_status = 'PAID'"


def assert_blocked(claims, text, code):
    plan = build(claims, text)
    assert not any(asset.kind == "metric" for asset in plan.assets.values())
    codes = [c.blocker_code for c in claims if c.statement.statement_type == "formula"]
    assert codes == (code if isinstance(code, list) else [code] * len(codes))


def physical(formula, text, target, **changes):
    item = (
        receipt(
            formula=formula, formula_span=formula, source_tables=[TABLE], grain_columns=["item_num"]
        )
        | changes
    )
    return verified("formula", formula, raw=text, target=target, items=[item])


@pytest.mark.parametrize("suffix", [".", "。", ";", "；"])
@pytest.mark.parametrize("pipe", [True, False])
@pytest.mark.parametrize("via_peer", [True, False])
def test_declarations_survive_markdown_and_punctuation(suffix, pipe, via_peer):
    def line(key, value):
        return f"| {key} | {value}{suffix} |" if pipe else f"{key}: {value}{suffix}"

    formula = "SUM(o_price_gap_cny)"
    declarations = [line("Table", TABLE), line("Grain", "item_num")]
    text = "\n".join([formula, *declarations])
    if via_peer:
        claims = [verified("formula", formula)] + [
            verified("definition", value, n) for n, value in enumerate(declarations, 2)
        ]
    else:
        claims = [physical(formula, text, "总量")]
    (variant,), ambiguous = document_variants(claims, text, {}, {})
    assert not ambiguous and not variant.ambiguous and not variant.explicit_grain_invalid
    assert variant.evidence.source_tables == [TABLE]
    assert variant.evidence.grain_columns == ["item_num"]
    assert not variant.field_labels
    plan = build(claims, text)
    assert plan.assets[claims[0].ref].kind == "metric"


@pytest.mark.parametrize("pipe", [True, False])
@pytest.mark.parametrize("reverse", [True, False])
def test_shared_declarations_build_two_metrics(pipe, reverse):
    formulas = ["SUM(o_price_gap_cny)", "AVG(c2u_bank_rate)"]
    declarations = (
        f"| Table | {TABLE} |\n| Grain | item_num |" if pipe else f"Table: {TABLE}\nGrain: item_num"
    )
    text = "\n".join([*formulas, declarations])
    claims = [physical(f, text, t) for f, t in zip(formulas, ["总量", "均值"], strict=True)]
    if reverse:
        claims.reverse()
    variants, ambiguous = document_variants(claims, text, {}, {})
    assert len(variants) == 2 and not ambiguous
    assert all(not c.ambiguous for c in variants)
    plan = build(claims, text)
    assert len({c.ref for c in claims}) == 2
    assert all(plan.assets[c.ref].kind == "metric" for c in claims)


def test_filter_receipt_can_confirm_a_bare_column():
    formula = "SUM(x)"
    excerpt = f"{formula}\nweight_kg > 1\nTable: db.t"
    item = receipt(
        formula=formula,
        formula_span=formula,
        source_tables=["db.t"],
        filters=[dict(kind="REQUIRED", expression="weight_kg > 1", source_span="L2")],
    )
    parent = verified("formula", formula, raw=excerpt, items=[item])
    line = "Weight | weight_kg | db.t"
    peer = verified("definition", line, 4)
    (candidate,), _ = document_variants([parent, peer], f"{excerpt}\n{line}", {}, {})
    assert not candidate.filter_mismatch and not candidate.ambiguous
    assert [label.label for label in candidate.field_labels] == ["Weight"]


@pytest.mark.parametrize("border", ["", "|"])
@pytest.mark.parametrize("column", ["weight_kg", "`weight_kg`"])
def test_field_label_with_confirmed_column(border, column):
    line = f"{border} Weight | {column} | db.t {border}".strip()
    peer = verified("definition", line, 2)
    formula = "SUM(weight_kg)"
    text = f"{formula}\n{line}"
    parent = verified("formula", formula)
    (candidate,), _ = document_variants([parent, peer], text, {}, {})
    (label,) = candidate.field_labels
    assert (label.field, label.label, label.table) == ("weight_kg", "Weight", "db.t")
    assert label.spans == tuple(peer.spans())
    (private,), _ = document_variants(
        [parent, peer], text, {}, {}, restricted_identifiers={"Weight"}
    )
    assert not private.field_labels


@pytest.mark.parametrize(
    "extra,base,change,code",
    [
        (SECOND, {}, dict(formula=SECOND, formula_span=SECOND), "EVIDENCE_MISSING"),
        ("Table: db.other", {}, dict(source_tables=["db.other"]), "MULTI_SOURCE_UNSUPPORTED"),
        (
            "Grain: order_status",
            {},
            dict(grain_columns=["order_status"]),
            "AMBIGUOUS_SIBLING_OWNER",
        ),
        (
            "GROUP BY item_num\nGROUP BY order_status",
            dict(dimensions=["item_num"]),
            dict(dimensions=["order_status"]),
            "AMBIGUOUS_SIBLING_OWNER",
        ),
        (
            f"{PAID}\norder_status = 'OPEN'",
            dict(filters=[dict(kind="REQUIRED", expression=PAID, source_span="L4")]),
            dict(
                filters=[
                    dict(kind="REQUIRED", expression="order_status = 'OPEN'", source_span="L5")
                ]
            ),
            "AMBIGUOUS_SIBLING_OWNER",
        ),
        (
            PAID,
            dict(filters=[dict(kind="REQUIRED", expression=PAID, source_span="L4")]),
            dict(filters=[dict(kind="EXAMPLE", expression=PAID, source_span="L4")]),
            "AMBIGUOUS_SIBLING_OWNER",
        ),
    ],
)
def test_receipts_cannot_disagree_on_physical_values(extra, base, change, code):
    text = f"{FIRST}\nTable: {TABLE}\nGrain: item_num\n{extra}"
    parent = physical(FIRST, text, "总量", **base)
    items = parent.sources[0].rules[0]["physical_evidence"]
    items.append(items[0] | dict(candidate_id="rival") | change)
    variants, _ = document_variants([parent], text, {}, {})
    assert not variants or variants[0].ambiguous
    assert_blocked([parent], text, code)


def test_receipt_filter_pins_are_provenance_and_still_checked():
    text = "SUM(x)\nx > 1"
    items = [
        receipt(
            formula="SUM(x)",
            formula_span="SUM(x)",
            candidate_id=f"c{i}",
            filters=[dict(kind="REQUIRED", expression="x > 1", source_span=pin)],
        )
        for i, pin in enumerate(["L2", "x > 1"])
    ]
    parent = verified("formula", "SUM(x)", raw=text, items=items)
    (variant,), _ = document_variants([parent], text, {}, {})
    assert not variant.ambiguous and not variant.filter_mismatch
    assert variant.evidence.required_filters == ["x > 1"]
    items[1]["filters"][0]["source_span"] = "L1"
    parent = verified("formula", "SUM(x)", raw=text, items=items)
    assert not document_variants([parent], text, {}, {})[0]
    assert_blocked([parent], text, "EVIDENCE_MISSING")


@pytest.mark.parametrize("independent_receipts", [True, False])
def test_shared_peer_declarations_need_independent_attribution(independent_receipts):
    formulas = {"第一": FIRST, "第二": SECOND}
    lines = [f"Table: {TABLE}", "Grain: item_num"]
    text = "\n".join([*formulas.values(), *lines])
    if independent_receipts:
        claims = [physical(f, text, target) for target, f in formulas.items()]
        targets = ["元数据"]
    else:
        claims = [
            verified("formula", f, n, target=t) for n, (t, f) in enumerate(formulas.items(), 1)
        ]
        targets = list(formulas)
    peers = [
        verified("definition", line, n, target=t)
        for t in targets
        for n, line in enumerate(lines, 3)
    ]
    variants, ambiguous = document_variants(claims + peers, text, {}, {})
    assert not ambiguous and len(variants) == 2
    for candidate in variants:
        assert not candidate.ambiguous
        assert candidate.evidence.source_tables == [TABLE]
        assert candidate.evidence.grain_columns == ["item_num"]
        assert {r.kind for r in candidate.contributions} == {"source_table", "grain"}
    plan = build(claims + peers, text)
    assert not plan.review_blockers
    assert len({c.ref for c in claims}) == 2
    assert all(c.destination == "metric" and plan.assets[c.ref].kind == "metric" for c in claims)
    assert all(p.ref in {c.ref for c in claims} for p in peers)
    assert all(sum(peer in c.peers for c in variants) == 1 for peer in peers)


@pytest.mark.parametrize("damage", ["table", "grain", "filter", "unassigned", "mapping"])
def test_shared_declarations_do_not_waive_conflicts(damage):
    extra = {
        "table": "Table: db.other",
        "grain": "Grain: order_status",
        "filter": f"WHERE {PAID}",
        "unassigned": f"WHERE {PAID}",
        "mapping": f"| Price | `o_price_gap_cny` | {TABLE} |",
    }[damage]
    text = f"{FIRST}\n{SECOND}\nTable: {TABLE}\nGrain: item_num\n{extra}"
    changes = {
        "table": dict(source_tables=["db.other"]),
        "grain": dict(grain_columns=["order_status"]),
    }.get(damage, {})
    claims = [physical(FIRST, text, "第一"), physical(SECOND, text, "第二", **changes)]
    if damage in ("filter", "mapping"):
        kind = "filter" if damage == "filter" else "definition"
        claims.extend(verified(kind, extra, 5, target=name) for name in ("第一", "第二"))
    variants, _ = document_variants(claims, text, {}, {})
    assert len(variants) == 2
    if damage == "unassigned":
        assert all(c.filter_mismatch for c in variants)
        assert_blocked(claims, text, "FILTER_EVIDENCE_MISMATCH")
    else:
        assert all(c.ambiguous for c in variants)
        expected = "AMBIGUOUS_SIBLING_OWNER"
        codes = [expected, "GRAIN_MISMATCH"] if damage == "grain" else expected
        assert_blocked(claims, text, codes)


@pytest.mark.parametrize("pin", ["L5", PAID])
def test_rival_filter_roles_block_both_metrics(pin):
    text = f"{FIRST}\n{SECOND}\nTable: {TABLE}\nGrain: item_num\n{PAID}"
    claims = [
        physical(formula, text, name, filters=[dict(kind=role, expression=PAID, source_span=pin)])
        for formula, name, role in [(FIRST, "第一", "REQUIRED"), (SECOND, "第二", "EXAMPLE")]
    ]
    assert_blocked(claims, text, "AMBIGUOUS_SIBLING_OWNER")


@pytest.mark.parametrize(
    "table, grain",
    [
        (f"Table: {TABLE}", "Grain: item_num; order_status IN ('PAID')"),
        (f"Table: {TABLE}", "Grain: item_num; Grain: order_status"),
        (f"第一 Table: {TABLE}", "Grain: item_num"),
        (f"Table: {TABLE}", "第一 Grain: item_num"),
    ],
)
def test_qualified_declarations_are_exclusive(table, grain):
    text = f"{FIRST}\n{SECOND}\n{table}\n{grain}"
    claims = [physical(FIRST, text, "第一"), physical(SECOND, text, "第二")]
    assert_blocked(claims, text, "AMBIGUOUS_SIBLING_OWNER")


@pytest.mark.parametrize(
    "line",
    [
        "Grain: x,y,",
        "Grain: x +",
        "| Grain | x / |",
        "| Grain | x | y |",
        "Not Grain: x.",
        "| Not Table | db.t |",
    ],
)
def test_no_partial_or_negative_declarations(line):
    parent = verified("formula", "SUM(x)")
    peer = verified("definition", line, 2)
    (variant,), _ = document_variants([parent, peer], f"SUM(x)\n{line}", {}, {})
    assert not variant.evidence.grain_columns and not variant.evidence.source_tables


@pytest.mark.parametrize("column_key", ["physical_column", "verified_b_column_name"])
def test_bare_identifier_requires_independent_support_and_table_agreement(column_key):
    line = "Weight | weight_kg | db.t"
    peer = verified("definition", line)
    assert not verified_field_labels([peer], document_text=line)
    source = peer.sources[0]
    source.rules[0]["mention_ids"] = ["m"]
    pair = {"verified_b_table_fqn": "db.t", column_key: "weight_kg"}
    source.mentions = [dict(mention_id="m", physical_candidates=[pair])]
    (label,) = verified_field_labels([peer], document_text=line)
    assert label.label == "Weight"
    pair["verified_b_table_fqn"] = "db.other"
    assert not verified_field_labels([peer], document_text=line)
    pair.update(verified_b_table_fqn="db.t", physical_mapping_blocked=True)
    assert not verified_field_labels([peer], document_text=line)


def link_fields(claim, column, *tables):
    source = claim.sources[0]
    source.rules[0]["mention_ids"] = ["m"]
    pairs = [dict(verified_b_table_fqn=t, physical_column=column) for t in tables]
    source.mentions = [dict(mention_id="m", physical_candidates=pairs)]


def test_abbreviation_cannot_bridge_rival_catalogs():
    line = "Weight | weight_kg | dm.t"
    peer = verified("definition", line)
    link_fields(peer, "dm.t.WEIGHT_KG", "catA.dm.t")
    assert [v.label for v in verified_field_labels([peer], document_text=line)] == ["Weight"]
    link_fields(peer, "dm.t.WEIGHT_KG", "catA.dm.t", "catB.dm.t")
    assert not verified_field_labels([peer], document_text=line)


@pytest.mark.parametrize("rival", [False, True])
def test_peer_binding_and_label_require_one_compatible_catalog(rival):
    line = f"Price | o_price_gap_cny | {TABLE}"
    text = f"{FIRST}\n{line}\nGrain: item_num"
    peer = verified("definition", line, 2)
    tables = ["hive." + TABLE]
    if rival:
        tables.append("other." + TABLE)
    link_fields(peer, TABLE + ".O_PRICE_GAP_CNY", *tables)
    claims = [verified("formula", FIRST), peer, verified("definition", "Grain: item_num", 3)]
    (candidate,), _ = document_variants(claims, text, {}, {})
    if rival:
        assert not candidate.evidence.source_tables and not candidate.field_labels
        assert_blocked(claims, text, "DEPENDENCY_BLOCKED")
        assert peer.blocker_code == "BUSINESS_RULE_UNSUPPORTED"
    else:
        assert [label.label for label in candidate.field_labels] == ["Price"]
        plan = build(claims, text)
        assert plan.assets[claims[0].ref].kind == "metric"


@pytest.mark.parametrize("border", ["", "|"])
@pytest.mark.parametrize("column", ["o_price_gap_cny", "`o_price_gap_cny`"])
@pytest.mark.parametrize("tables", [("dm.other",), ("catA." + TABLE, "catB." + TABLE)])
def test_operand_mapping_must_agree_with_every_linked_table(border, column, tables):
    row = f"{border} Price | {column} | {TABLE} {border}".strip()
    text = f"{FIRST}\n{row}\nGrain: item_num"
    parent = physical(FIRST, text, "总量")
    link_fields(parent, "o_price_gap_cny", *tables)
    assert_blocked([parent], text, "EVIDENCE_MISSING")


@pytest.mark.parametrize("separator", [",", "，"])
@pytest.mark.parametrize("tail", ["  order_status", "  + order_status", "  - order_status"])
@pytest.mark.parametrize("peer", [True, False])
def test_trailing_separator_never_finishes_a_grain(separator, tail, peer):
    line = "Grain: item_num" + separator
    text = f"{FIRST}\nTable: {TABLE}\n{line}\n{tail}"
    if peer:
        claims = [
            verified("formula", FIRST),
            verified("definition", f"Table: {TABLE}", 2),
            verified("definition", line, 3),
        ]
        assert_blocked(claims, text, "GRAIN_UNPROVEN")
    else:
        assert_blocked([physical(FIRST, text, "总量")], text, "EVIDENCE_MISSING")


@pytest.mark.parametrize("negative", [True, False])
@pytest.mark.parametrize("peer", [True, False])
@pytest.mark.parametrize(
    "key,value,other",
    [
        ("Grain", "item_num", f"Table: {TABLE}"),
        ("Table", TABLE, "Grain: item_num"),
    ],
)
def test_declaration_offsets_require_positive_full_line(negative, peer, key, value, other):
    prefix = "Not " if negative else " "
    if peer:
        prefix = "| " + prefix
        excerpt = f"{key} | {value}"
        text = f"{prefix}{excerpt} |\n{FIRST}\n{other}"
        claims = [
            verified("formula", FIRST, 2),
            verified("definition", other, 3),
            verified("definition", excerpt),
        ]
        code = "GRAIN_UNPROVEN" if key == "Grain" else "DEPENDENCY_BLOCKED"
    else:
        # Fingerprinted offsets may only refer to one line.
        excerpt = f"{FIRST}; {key}: {value}"
        text = f"{prefix}{excerpt}\n{other}"
        omit = {"source_tables": []} if key == "Grain" else {"grain_columns": []}
        claims = [verified("definition", other, 2), physical(FIRST, excerpt, "美元价差", **omit)]
        code = "EVIDENCE_MISSING"
    source = claims[-1].sources[0]
    source.anchor.update(start_offset=len(prefix), end_offset=len(prefix + excerpt))
    source.fingerprint = evidence_fingerprint(source.anchor, excerpt)
    if negative:
        assert_blocked(claims, text, code)
    else:
        plan = build(claims, text)
        assert plan.assets[claims[0].ref].kind == "metric"


@pytest.mark.parametrize("line", [f"Table: {TABLE}", f"| Table | {TABLE} |", f"Table | {TABLE}"])
def test_dated_table_reaches_pending_settlement(line):
    claims = [
        verified("formula", FIRST),
        verified("definition", line, 2, target="来源", effective_to="2026-12-31"),
        verified("definition", "Grain: item_num", 3, target="粒度"),
    ]
    plan = build(claims, f"{FIRST}\n{line}\nGrain: item_num")
    assert not plan.review_blockers
    assert all(c.destination == "pending_metrics" for c in claims)
    assert plan.assets[claims[0].ref].kind == "pending_metric"


@pytest.mark.parametrize("rival", [False, True])
def test_partial_receipt_under_one_claim_may_omit_but_not_contradict_facts(rival):
    text = f"{FIRST}\nTable: {TABLE}\nGrain: item_num"
    if rival:
        text += "\nGrain: order_status"
    parent = physical(FIRST, text, "总量")
    partial = receipt(formula=FIRST, formula_span=FIRST, candidate_id="partial")
    if rival:
        partial["grain_columns"] = ["order_status"]
    parent.sources[0].rules[0]["physical_evidence"].append(partial)
    if rival:
        assert_blocked([parent], text, "AMBIGUOUS_SIBLING_OWNER")
    else:
        plan = build([parent], text)
        assert plan.assets[parent.ref].kind == "metric"


@pytest.mark.parametrize("peer", [True, False])
def test_abbreviated_table_preserves_linked_catalog_qualifier(peer):
    line = f"Price | o_price_gap_cny | {TABLE}"
    text = f"{FIRST}\n{line}\nGrain: item_num"
    if peer:
        p = verified("definition", line, 2)
        link_fields(p, "o_price_gap_cny", "other." + TABLE)
        claims = [verified("formula", FIRST), p, verified("definition", "Grain: item_num", 3)]
        plan = build(claims, text)
    else:
        parent = physical(FIRST, text, "总量")
        link_fields(parent, "o_price_gap_cny", "other." + TABLE)
        plan = build([parent], text)
    assert all(c.destination != "metric" for c in plan.claims)


@pytest.mark.parametrize("confirmed_col", ["o_price_gap_cny", "c2u_bank_rate"])
def test_partial_consistent_metadata_does_not_reject_other_operand(confirmed_col):
    formula = "SUM(o_price_gap_cny * c2u_bank_rate)"
    text = (
        f"{formula}\n"
        f"| 价差 | `o_price_gap_cny` | {TABLE} |\n"
        f"| 汇率 | `c2u_bank_rate` | {TABLE} |\n"
        f"Grain: item_num"
    )
    parent = physical(formula, text, "美元价差")
    link_fields(parent, confirmed_col, "hive." + TABLE)
    plan = build([parent], text)
    assert not plan.review_blockers
    assert plan.assets[parent.ref].kind == "metric"


@pytest.mark.parametrize(
    "pins",
    [
        (PAID, PAID),
        (PAID, f"| {PAID} | 必须执行 |"),
        (PAID, "L8"),
    ],
)
def test_contested_where_table_row_blocks_as_ambiguous_not_mismatch(pins):
    row = f"| {PAID} | 必须执行 |"
    text = (
        f"{FIRST}\n{SECOND}\nTable: {TABLE}\nGrain: item_num\n"
        f"## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n{row}"
    )
    claims = [
        physical(
            formula,
            text,
            name,
            filters=[dict(kind="REQUIRED", expression=PAID, source_span=pin)],
        )
        for (formula, name), pin in zip([(FIRST, "第一"), (SECOND, "第二")], pins, strict=True)
    ]
    assert_blocked(claims, text, "AMBIGUOUS_SIBLING_OWNER")


def test_bare_filter_claim_competing_with_named_peer_on_where_row_is_ambiguous():
    row = f"| {PAID} | 必须执行 |"
    text = (
        f"{FIRST}\n{SECOND}\nTable: {TABLE}\nGrain: item_num\n"
        f"## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n{row}"
    )
    first = physical(
        FIRST,
        text,
        "第一",
        filters=[dict(kind="REQUIRED", expression=PAID, source_span=PAID)],
    )
    second = physical(
        SECOND,
        text,
        "第二",
        filters=[dict(kind="REQUIRED", expression=PAID, source_span=PAID)],
    )
    peer = verified("filter", row, 8, target="第二")
    assert_blocked([first, second, peer], text, "AMBIGUOUS_SIBLING_OWNER")
