from types import SimpleNamespace

import pytest

from semantica_agent.modules.distillation.evidence_ledger import mention_context
from semantica_agent.modules.distillation.mapping_evidence import CandidateIndex, receipts_for

TABLE = "hive.air_dw.orders"
POSITION = dict(section_id="s", start_line=1, end_line=1)
SOURCE = f"订单终端对应 {TABLE} 的 client_os。"
MENTION = dict(**POSITION, normalized_term="订单终端", statement_type="definition", mention_id="a")
MAPPING = dict(proposed_table_ref=TABLE, proposed_column="client_os")
CANDIDATE = dict(**POSITION, term="订单终端", **MAPPING, summary="无关的描述")
MANIFEST = dict(
    graph=[
        dict(
            zone="B",
            kind="table",
            id="table:" + TABLE,
            payload=dict(
                query_policy="queryable",
                table_fqn=TABLE,
                columns=[dict(name="client_os", comment="不应发给模型")],
            ),
        )
    ],
    quarantine={},
)


def read(candidates, mention=MENTION, *, manifest=MANIFEST, text=SOURCE):
    index = CandidateIndex(manifest)
    index.load_document(dict(candidates=candidates))
    return index.enrich(mention, text)


def test_project_just_the_same_definition_and_its_checked_columns():
    result = read([CANDIDATE, CANDIDATE])
    expected = [dict(**MAPPING, b_column_verified=True)]
    assert "physical_candidates" not in MENTION
    assert mention_context(result)["physical_candidates"] == expected
    other = dict(mention_context(result), mention_id="b", physical_candidates=[{}])
    row = SimpleNamespace(
        mentions=[other, result],
        rules=[
            dict(fingerprint="f", mention_ids=["a"]),
            dict(fingerprint="other", mention_ids=["b"]),
        ],
    )
    assert receipts_for([row], "f") == expected
    assert receipts_for([row], "unknown") == []


@pytest.mark.parametrize(
    "changed",
    [
        dict(section_id="other"),
        dict(start_offset=1, end_offset=9),
        dict(start_line=2, end_line=2),
        dict(term="交易金额"),
    ],
)
def test_never_borrow_a_mapping_from_another_span_or_target(changed):
    assert read([dict(CANDIDATE, **changed)]) == MENTION
    assert (
        read([CANDIDATE], dict(MENTION, statement_type="formula")).get("physical_candidates")
        is None
    )
    index = CandidateIndex(MANIFEST)
    index.load_document(dict(candidates=[CANDIDATE]))
    index.load_document(dict(candidates=[]))
    assert index.enrich(MENTION, SOURCE) == MENTION


@pytest.mark.parametrize(
    "candidate",
    [
        dict(CANDIDATE, proposed_column="client"),
        dict(CANDIDATE, proposed_predicate="paid > 0"),
        dict(CANDIDATE, physical_mapping_blocked=True),
        dict(CANDIDATE, proposed_table_ref=None),
    ],
)
def test_unsupported_bindings_remain_blockers_without_revealing_the_candidate(candidate):
    result = read([candidate], text=SOURCE + " WHERE NOT (paid > 0)")
    assert result["physical_candidates"] == [{"physical_mapping_blocked": True}]


def test_quarantine_and_duplicate_candidates_cannot_turn_into_a_unique_match():
    denied = dict(MANIFEST, quarantine={"table:" + TABLE: ["scope"]})
    result = read([CANDIDATE], manifest=denied)
    assert result["physical_candidates"] == [{"physical_mapping_blocked": True}]
    both = read([CANDIDATE, dict(CANDIDATE, proposed_column="other")])
    assert len(both["physical_candidates"]) == 2
    assert both["physical_candidates"][1]["physical_mapping_blocked"]
