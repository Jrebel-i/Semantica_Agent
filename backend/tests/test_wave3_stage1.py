import pytest
from test_stage1_p04_p05 import policy

from semantica_agent.modules.distillation.mapping_evidence import CandidateIndex
from semantica_agent.modules.documents.checkpoints import STAGE1_BEHAVIORAL_REVISION
from semantica_agent.modules.documents.semantic_migration import (
    _KNOWLEDGE_PROMPTS,
    _PATCH_PROMPTS,
    _ROUTE_GUIDANCE,
    PROMPTS,
    plan_digest_v3,
)
from semantica_agent.modules.documents.semantic_wire import (
    KnowledgeRepairWireV3,
    Stage1RepairWireV3,
    WireClaim,
)
from semantica_agent.semantic_audit.binding import SemanticClaimView, validate_semantic_binding
from semantica_agent.semantic_audit.contracts import ObligationItem
from semantica_agent.semantic_audit.wire import ResolvedEvidence


def test_subject_and_fidelity_guidance_is_shared_across_extraction_and_repairs():
    expected_sentences = (
        "When a document or section governs a single named semantic subject, use that subject as "
        "term for its formulas, source declarations, filters, dimensions, grains, boundaries, and "
        "attributes.",
        "Do not turn generic section titles or attribute labels into separate terms.",
        "Keep independently defined business concepts under their own terms.",
        "Preserve comparison operators, SQL predicates, and formula expressions verbatim in claim "
        "and conditions.",
        "Never omit or paraphrase operators such as <=, >=, =, or IN.",
        "Omit empty or dash placeholders (— or -) or describe them neutrally.",
        "If the source contains no negation, never infer negation or unrestricted scope "
        "(such as 'no restriction').",
    )
    for prompts, schema in (
        (PROMPTS, Stage1RepairWireV3),
        (_KNOWLEDGE_PROMPTS, KnowledgeRepairWireV3),
    ):
        for prompt in (prompts["extract"], prompts["repair"], _PATCH_PROMPTS[schema]):
            assert _ROUTE_GUIDANCE in prompt
            for sentence in expected_sentences:
                assert sentence in prompt


def test_explicit_column_candidates_are_warehouse_only_and_guarded():
    expected_sentences = (
        "For an explicit definition-to-column mapping, emit proposed_table_ref and singular "
        "proposed_column\nwith the same term and span as the definition.",
        "Emit proposed_table_ref and proposed_column only when the source explicitly maps that "
        "term itself to that column, not when listing a supporting operand, referenced field, or "
        "source table of a composite subject.",
    )
    for prompt in (PROMPTS["extract"], PROMPTS["repair"], _PATCH_PROMPTS[Stage1RepairWireV3]):
        for sentence in expected_sentences:
            assert sentence in prompt
        assert "proposed_columns" not in prompt
    for prompt in (*_KNOWLEDGE_PROMPTS.values(), _PATCH_PROMPTS[KnowledgeRepairWireV3]):
        assert "proposed_column" not in prompt
        assert "proposed_table_ref" not in prompt


def test_grounding_revision_changes_stage1_plan_identity(monkeypatch):
    def digest():
        return plan_digest_v3(policy(), "parser", "content", "knowledge_only", [])

    assert STAGE1_BEHAVIORAL_REVISION["grounding_binding"] == "stage1-wave-c-v3"
    current = digest()
    monkeypatch.setitem(STAGE1_BEHAVIORAL_REVISION, "grounding_binding", "stage1-wave-c-v2")
    assert digest() != current


@pytest.mark.parametrize(
    "kind,statement_type,source,faithful,altered,defect",
    [
        (
            "FACT",
            "definition",
            "| finished_time | ✅ | GROUP BY | — |",
            "finished_time ✅ GROUP BY",
            "finished_time ✅ GROUP BY 无限制",
            "NEGATION_INVERSION",
        ),
        (
            "FILTER",
            "filter",
            "day_num <= STR_TO_TIME(end_time)",
            "day_num <= STR_TO_TIME(end_time)",
            "day_num has upper bound STR_TO_TIME(end_time)",
            "FORMULA_OR_UNIT_DRIFT",
        ),
    ],
)
def test_binding_requires_neutral_placeholders_and_verbatim_operators(
    kind, statement_type, source, faithful, altered, defect
):
    obligation = ObligationItem(id="o", kind=kind, polarity="REQUIRED", source_span=source)
    evidence = ResolvedEvidence("s", "p", 1, 1, None, None, source)

    def defects(text):
        wire = WireClaim(term="订单指标", type=statement_type, claim=text, lines=[1, 1])
        claim = SemanticClaimView(wire.type, wire.claim)
        return [d.code for d in validate_semantic_binding(obligation, [claim], evidence)]

    assert defects(faithful) == []
    assert defects(altered) == [defect]


def test_candidate_enrichment_requires_explicit_candidate_and_ignores_formula():
    table = "hive.air_dw.orders"
    column = "total_profit_cny"
    subject = "机票总利润"
    payload = dict(
        query_policy="queryable",
        table_fqn=table,
        columns=[dict(name=column), dict(name="client_os")],
    )
    index = CandidateIndex(
        {
            "graph": [dict(zone="B", kind="table", id="table:" + table, payload=payload)],
            "quarantine": {},
        }
    )
    index.load_document(
        dict(
            candidates=[
                dict(
                    section_id="s",
                    start_line=1,
                    end_line=1,
                    term=subject,
                    proposed_table_ref=table,
                    proposed_column=column,
                )
            ]
        )
    )
    explicit_def = dict(
        section_id="s",
        start_line=1,
        end_line=1,
        normalized_term=subject,
        statement_type="definition",
    )
    assert index.enrich(explicit_def, f"{subject} 对应 {table}.{column}")[
        "physical_candidates"
    ] == [dict(proposed_table_ref=table, proposed_column=column, b_column_verified=True)]
    # A supporting field row without an explicit term-to-column candidate produces no binding.
    supporting_field_def = dict(explicit_def, start_line=2, end_line=2)
    assert not index.enrich(supporting_field_def, f"| client_os | {table} | — |").get(
        "physical_candidates"
    )
    formula = dict(explicit_def, statement_type="formula")
    assert not index.enrich(formula, f"SUM({column})").get("physical_candidates")
