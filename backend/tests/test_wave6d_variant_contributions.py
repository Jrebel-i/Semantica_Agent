import pytest
from test_sql_variant_integration import claim
from test_verified_variant_evidence import receipt, verified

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
