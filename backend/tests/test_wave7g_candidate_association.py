"""Wave 7G regression coverage for frozen physical declarations."""

from types import SimpleNamespace

import pytest
from test_migration_candidate_evidence import CANDIDATE, MANIFEST, MAPPING, MENTION, SOURCE, TABLE
from test_wave7a_wire_protocol import spans

from semantica_agent.modules.distillation.evidence_sources import _original
from semantica_agent.modules.distillation.mapping_evidence import CandidateIndex, receipts_for
from semantica_agent.modules.documents import semantic_migration as migration

SCOPE = dict(doc_id="doc", version_id="v")
OWNER = dict(MENTION, **SCOPE, end_line=2)
ITEM = dict(CANDIDATE, start_line=2, end_line=2)
TEXT = "Definition\n" + SOURCE
VERIFIED = [dict(MAPPING, b_column_verified=True)]
BLOCKED = [{"physical_mapping_blocked": True}]


def enrich(
    mention=OWNER, candidate=ITEM, text=TEXT, *, peers=(), manifest=MANIFEST, full_lines=None
):
    index = CandidateIndex(manifest)
    index.load_document(dict(**SCOPE, mentions=[mention, *peers], candidates=[candidate]))
    return index.enrich(mention, text, full_lines=full_lines)


@pytest.mark.parametrize("kind", ["definition", "enum", "enumeration", "concept", "dimension"])
def test_supporting_line_reaches_only_the_linked_rule(kind):
    mention = enrich(dict(OWNER, statement_type=kind))
    row = SimpleNamespace(mentions=[mention], rules=[dict(fingerprint="f", mention_ids=["a"])])
    assert receipts_for([row], "f") == VERIFIED
    assert receipts_for([row], "other") == []


@pytest.mark.parametrize("kind", ["formula", "filter", "metric", "reference", "process", "skip"])
def test_other_routes_do_not_gain_mapping_receipts(kind):
    assert "physical_candidates" not in enrich(
        dict(OWNER, start_line=2, statement_type=kind), text=SOURCE
    )


def test_offset_slice_on_supporting_line_cannot_use_surrounding_identifiers():
    start = SOURCE.index(TABLE)
    item = dict(ITEM, start_offset=start, end_offset=len(SOURCE))
    assert enrich(candidate=item)["physical_candidates"] == VERIFIED
    short = dict(item, end_offset=start + len(TABLE))
    assert enrich(candidate=short)["physical_candidates"] == BLOCKED
    sliced = dict(OWNER, start_line=2, start_offset=start - 1, end_offset=len(SOURCE))
    assert "physical_candidates" not in enrich(sliced, item, SOURCE[start - 1 :])
    lines = [dict(text="Definition"), dict(text=SOURCE)]
    result = enrich(sliced, item, SOURCE[start - 1 :], full_lines=lines)
    assert result["physical_candidates"] == VERIFIED


@pytest.mark.parametrize(
    "change", [dict(start_line=1), dict(start_line=2), dict(statement_type="enum")]
)
def test_competing_owner_prevents_even_an_exact_match(change):
    exact = dict(OWNER, start_line=2)
    peer = dict(OWNER, mention_id="b", **change)
    assert "physical_candidates" not in enrich(exact, text=SOURCE, peers=[peer])
    assert "physical_candidates" not in enrich(peer, peers=[exact])


@pytest.mark.parametrize(
    "change",
    [
        dict(doc_id="other"),
        dict(version_id="old"),
        dict(section_id="other"),
        dict(term="other"),
        dict(start_line=3, end_line=3),
        dict(start_line=1, end_line=3),
    ],
)
def test_foreign_or_overwide_declarations_are_not_owned(change):
    assert "physical_candidates" not in enrich(
        dict(OWNER, start_line=2), dict(ITEM, **change), SOURCE
    )


def test_unrelated_peer_does_not_compete_and_blockers_never_disclose_names():
    peer = dict(OWNER, mention_id="b", end_line=1)
    assert enrich(peers=[peer])["physical_candidates"] == VERIFIED
    assert (
        enrich(candidate=dict(ITEM, physical_mapping_blocked=True))["physical_candidates"]
        == BLOCKED
    )
    assert enrich(manifest={})["physical_candidates"] == BLOCKED
    assert enrich(text=SOURCE + "\nOther")["physical_candidates"] == BLOCKED


@pytest.mark.parametrize("suffix", ["_suffix", "＿suffix"])
def test_offset_cannot_turn_a_longer_identifier_into_a_verified_column(suffix):
    declaration = TABLE + ".client_os"
    item = dict(ITEM, start_offset=0, end_offset=len(declaration))
    result = enrich(candidate=item, text="Definition\n" + declaration + suffix)
    assert "physical_candidates" not in result


@pytest.mark.parametrize("suffix", ["_suffix", "＿suffix", " more"])
def test_registered_e1_boundary_uses_the_frozen_line(suffix):
    text = f"x {TABLE}.client_os".rjust(256) + suffix
    owned = spans(text)
    row = dict(
        source_id="p1_s1",
        claims=[dict(term="x", type="definition", claim="x", ref="e1")],
        candidates=[dict(term="x", summary="x", ref="e1", **MAPPING)],
    )
    cleaned = migration._clean_warehouse_reply(
        dict(sources=[row]), set(), [], patch=False, spans=owned, blocked_sources=set()
    )
    result = migration._validate_extract(owned, "v", "warehouse", cleaned)
    items, _, _ = result.sanitize(owned, "warehouse")
    item = items[0]
    assert (item["start_offset"], item["end_offset"]) == (0, 256)
    meta = dict(parser_version="p", content_sha256="hash")
    mention = dict(MENTION, normalized_term="x", parser_version="p", start_offset=0, end_offset=256)
    lines = [dict(line_no=1, section_id="s", text=text)]
    _, excerpt = _original(mention, meta, dict(**meta, lines=lines))
    assert "physical_candidates" not in enrich(mention, item, excerpt)
    projected = enrich(mention, item, excerpt, full_lines=lines)
    assert projected.get("physical_candidates") == (VERIFIED if suffix == " more" else None)


@pytest.mark.parametrize("prefix", ["before_", "before＿"])
def test_shared_left_offset_cannot_split_the_table_name(prefix):
    text = TABLE + ".client_os"
    bounds = dict(start_offset=len(prefix), end_offset=len(prefix + text))
    result = enrich(
        dict(MENTION, **bounds),
        dict(CANDIDATE, **bounds),
        text,
        full_lines=[dict(text=prefix + text)],
    )
    assert "physical_candidates" not in result


@pytest.mark.parametrize(
    ("source", "column"),
    [
        ("`hive`.`other`.`orders`.`client_os`", "`hive`.`other`.`orders`.`client_os`"),
        ("other.client_os", "client_os"),
        ("hive.other.orders.client_os", "orders.client_os"),
        ("`other` . `client_os`", "client_os"),
    ],
)
def test_conflicting_column_qualifiers_never_get_b_proof(source, column):
    text = f"x {QUOTED} / {source}"
    item, _ = extract(text, dict(proposed_table_ref=QUOTED, proposed_column=column))
    assert enrich(dict(MENTION, normalized_term="x"), item, text)["physical_candidates"] == BLOCKED


def test_composite_cannot_hide_an_unverified_singular_column():
    candidate = dict(ITEM, proposed_column="ghost", proposed_columns=["client_os"])
    assert enrich(candidate=candidate, text=TEXT + " ghost")["physical_candidates"] == BLOCKED


def test_compatible_qualified_column_can_be_verified():
    candidate = dict(ITEM, proposed_column="orders.client_os")
    text = f"Definition\n{TABLE}.client_os"
    assert enrich(candidate=candidate, text=text)["physical_candidates"] == [
        dict(MAPPING, proposed_column="orders.client_os", b_column_verified=True)
    ]


def test_supporting_line_cannot_drop_enclosing_predicate_negation():
    condition = TABLE + ".client_os = 1"
    candidate = dict(ITEM, proposed_predicate=condition)
    owner = dict(OWNER, end_line=3)
    text = f"WHERE NOT (\n    {condition}\n)"
    assert enrich(owner, candidate, text)["physical_candidates"] == BLOCKED
    bare = dict(ITEM, proposed_predicate="client_os = 1")
    assert enrich(owner, bare, text)["physical_candidates"] == BLOCKED
    assert enrich(owner, candidate, text.replace("NOT ", ""))["physical_candidates"] == [
        dict(MAPPING, proposed_predicate=condition, b_column_verified=True)
    ]


def test_explicit_blocker_survives_an_ungroundable_slice_alongside_valid_evidence():
    declaration = TABLE + ".client_os"
    text = "Definition\n" + declaration + " " + declaration + "_suffix"
    valid = dict(ITEM, start_offset=0, end_offset=len(declaration))
    blocked = dict(
        ITEM,
        physical_mapping_blocked=True,
        proposed_column="ghost",
        start_offset=len(declaration) + 1,
        end_offset=2 * len(declaration) + 1,
    )
    index = CandidateIndex(MANIFEST)
    index.load_document(dict(**SCOPE, mentions=[OWNER], candidates=[valid, blocked]))
    assert index.enrich(OWNER, text)["physical_candidates"] == VERIFIED + BLOCKED
    assert "physical_candidates" not in enrich(candidate=dict(blocked, doc_id="other"), text=text)
    peer = dict(OWNER, mention_id="other")
    assert "physical_candidates" not in enrich(candidate=blocked, text=text, peers=[peer])


def test_candidate_only_input_verifies_only_exact_positions():
    index = CandidateIndex(MANIFEST)
    index.load_document(dict(**SCOPE, candidates=[ITEM]))
    assert "physical_candidates" not in index.enrich(OWNER, TEXT)
    assert index.enrich(dict(OWNER, start_line=2), SOURCE)["physical_candidates"] == VERIFIED


def test_candidate_only_input_preserves_explicit_blockers_and_missing_b_proof():
    index = CandidateIndex({})
    for candidate in (ITEM, dict(ITEM, physical_mapping_blocked=True)):
        index.load_document(dict(**SCOPE, candidates=[candidate]))
        assert index.enrich(OWNER, TEXT)["physical_candidates"] == BLOCKED


def test_touching_offset_peer_is_disjoint_but_an_overlapping_peer_blocks():
    start = SOURCE.index(TABLE)
    item = dict(ITEM, start_offset=start, end_offset=len(SOURCE))
    peer = dict(OWNER, mention_id="b", start_line=2, start_offset=0, end_offset=start)
    assert enrich(candidate=item, peers=[peer])["physical_candidates"] == VERIFIED
    overlap = dict(peer, end_offset=start + 1)
    assert "physical_candidates" not in enrich(candidate=item, peers=[overlap])


def test_snapshot_owner_identity_is_rechecked_when_enriching():
    index = CandidateIndex(MANIFEST)
    index.load_document(dict(**SCOPE, mentions=[OWNER], candidates=[ITEM]))
    for change in (dict(mention_id="b"), dict(doc_id="other"), dict(version_id="old")):
        assert "physical_candidates" not in index.enrich(dict(OWNER, **change), TEXT)
    index.load_document(dict(**SCOPE, mentions=[], candidates=[ITEM]))
    assert "physical_candidates" not in index.enrich(OWNER, TEXT)


QUOTED = "`hive`.`air_dw`.`orders`"


def clean_rows(text, mappings, echo="x", *, legacy=False):
    owned = spans(text)
    row = dict(
        source_id="p1_s1",
        claims=[dict(term="x", type="definition", claim=echo, lines=1)],
        candidates=[dict(term="x", summary=echo, lines=1, **mapping) for mapping in mappings],
    )
    cleaned = migration._clean_warehouse_reply(
        dict(sources=[row]),
        set(),
        [],
        patch=False,
        spans=owned,
        blocked_sources=set(),
        strict_restrictions=not legacy,
    )
    return owned, cleaned


@pytest.mark.parametrize(
    ("change", "echo"),
    [
        (dict(proposed_column="`ghost`"), "ghost"),
        (dict(proposed_table_ref="`hive`.`other`.`orders`"), "other"),
        (dict(proposed_table_ref="`hive`.`other`.`orders`"), "hive.other.orders"),
        (dict(proposed_table_ref="`hive`.`other`.`orders`"), "`hive`.`other`.`orders`"),
    ],
)
def test_quoted_rejections_protect_claim_and_summary(change, echo):
    _, cleaned = clean_rows(f"x {QUOTED}.`client_os`", [dict(MAPPING, **change)], echo)
    row = cleaned["sources"][0]
    assert row["claims"][0]["claim"] == migration.REDACTED_MAPPING
    assert row["candidates"][0]["summary"] == migration.REDACTED_MAPPING


def test_legacy_quoted_rejection_retains_original_replay_tokens():
    _, cleaned = clean_rows("x", [dict(proposed_column="`ghost`")], "ghost", legacy=True)
    assert cleaned["sources"][0]["claims"][0]["claim"] == "ghost"


@pytest.mark.parametrize(
    "valid", [MAPPING, dict(proposed_table_ref=QUOTED, proposed_column="`client_os`")]
)
@pytest.mark.parametrize("echo", ["orders", "hive", "other.orders", TABLE + ".client_os orders"])
@pytest.mark.parametrize("rejected_table", ["hive.other.orders", "`hive`.`other`.`orders`"])
def test_quoted_grounding_exempts_only_the_supported_mapping(valid, echo, rejected_table):
    text = f"x {QUOTED}.`client_os`"
    invalid = dict(MAPPING, proposed_table_ref=rejected_table)
    owned, cleaned = clean_rows(text, [valid, invalid], echo)
    row = cleaned["sources"][0]
    assert row["candidates"][0]["proposed_table_ref"] == valid["proposed_table_ref"]
    assert row["claims"][0]["claim"] == migration.REDACTED_MAPPING
    assert row["candidates"][0]["summary"] == migration.REDACTED_MAPPING
    result = migration._validate_extract(owned, "v", "warehouse", cleaned)
    items, blocked, _ = result.sanitize(owned, "warehouse")
    assert len(blocked) == 1
    index = CandidateIndex(MANIFEST)
    mention = dict(MENTION, normalized_term="x")
    index.load_document(dict(mentions=[mention], candidates=items))
    assert index.enrich(mention, text)["physical_candidates"] == VERIFIED + BLOCKED


def extract(text, mapping):
    owned, cleaned = clean_rows(text, [mapping])
    result = migration._validate_extract(owned, "v", "warehouse", cleaned)
    candidates, blocked, _ = result.sanitize(owned, "warehouse")
    return candidates[0], blocked


@pytest.mark.parametrize(
    "source", [f"{QUOTED}.`client_os`", f"{QUOTED} / `client_os`", f"{TABLE}.client_os"]
)
@pytest.mark.parametrize(
    "mapping", [MAPPING, dict(proposed_table_ref=QUOTED, proposed_column="`client_os`")]
)
def test_sql_segments_round_trip_through_wire_sanitation_and_b_proof(source, mapping):
    text = "x " + source
    item, blocked = extract(text, mapping)
    assert not blocked and not item.get("physical_mapping_blocked")
    mention = dict(MENTION, normalized_term="X")
    assert enrich(mention, item, text)["physical_candidates"] == VERIFIED


@pytest.mark.parametrize(
    "change",
    [
        dict(proposed_table_ref="`hive`.`other`.`orders`"),
        dict(proposed_column="client"),
        dict(proposed_column="other"),
    ],
)
def test_hallucinated_identifier_stays_blocked(change):
    text = f"x {QUOTED}.`client_os`"
    item, blocked = extract(text, dict(MAPPING, **change))
    assert blocked and item["physical_mapping_blocked"]
    assert not MAPPING.keys() & item.keys()
    assert enrich(dict(MENTION, normalized_term="x"), item, text)["physical_candidates"] == BLOCKED


def test_singular_and_composite_column_order_must_agree():
    manifest = dict(
        MANIFEST,
        graph=[
            dict(
                zone="B",
                kind="table",
                id="table:" + TABLE,
                payload=dict(
                    query_policy="queryable",
                    table_fqn=TABLE,
                    columns=[dict(name="order_no"), dict(name="client_os")],
                ),
            )
        ],
    )
    text = f"订单终端 {TABLE} order_no client_os"
    aligned = dict(
        CANDIDATE,
        proposed_table_ref=TABLE,
        proposed_column="order_no",
        proposed_columns=["order_no", "client_os"],
    )
    mismatched = dict(aligned, proposed_column="client_os")
    assert enrich(MENTION, aligned, text, manifest=manifest)["physical_candidates"] == [
        dict(
            proposed_table_ref=TABLE,
            proposed_column="order_no",
            proposed_columns=["order_no", "client_os"],
            b_column_verified=True,
        )
    ]
    assert enrich(MENTION, mismatched, text, manifest=manifest)["physical_candidates"] == BLOCKED


def test_contained_candidate_under_not_cannot_borrow_prior_positive_occurrence():
    predicate = f"{TABLE}.client_os = 1"
    negated = (
        f"WHERE {predicate} AND NOT (\n"
        f"    {predicate}\n"
        f"    AND order_no = 1)"
    )
    positive = (
        f"WHERE {predicate} AND (\n"
        f"    {predicate}\n"
        f"    AND order_no = 1)"
    )
    mention = dict(MENTION, start_line=1, end_line=3)
    item = dict(
        CANDIDATE,
        start_line=2,
        end_line=2,
        proposed_predicate=predicate,
    )
    assert enrich(mention, item, positive)["physical_candidates"] == [
        dict(MAPPING, proposed_predicate=predicate, b_column_verified=True)
    ]
    assert enrich(mention, item, negated)["physical_candidates"] == BLOCKED


@pytest.mark.parametrize(
    "col", ["orders.client_os", f"{TABLE}.client_os", f"{QUOTED}.`client_os`"]
)
def test_qualified_column_keeps_disclosure_exemption_when_rival_shares_component(col):
    text = f"x {QUOTED}.`client_os`"
    valid = dict(proposed_table_ref=TABLE, proposed_column=col)
    invalid = dict(proposed_table_ref="hive.other.orders", proposed_column="client_os")
    owned, cleaned = clean_rows(text, [valid, invalid], "x")
    row = cleaned["sources"][0]
    assert row["candidates"][0]["proposed_table_ref"] == TABLE
    assert row["candidates"][0]["proposed_column"] == col
    result = migration._validate_extract(owned, "v", "warehouse", cleaned)
    items, blocked, _ = result.sanitize(owned, "warehouse")
    assert len(blocked) == 1
    index = CandidateIndex(MANIFEST)
    mention = dict(MENTION, normalized_term="x")
    index.load_document(dict(mentions=[mention], candidates=items))
    pcs = index.enrich(mention, text)["physical_candidates"]
    assert any(p.get("b_column_verified") for p in pcs)
    assert {"physical_mapping_blocked": True} in pcs
