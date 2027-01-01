"""Synthetic verified grain and definition receipts against a frozen schema."""

from types import SimpleNamespace

import pytest

from semantica_agent.modules.distillation.evidence_identity import (
    Rule,
    evidence_fingerprint,
    semantic_fingerprint,
)
from semantica_agent.modules.distillation.mapping_evidence import CandidateIndex, receipts_for
from semantica_agent.modules.distillation.migration_mappings import (
    BindingOutcome,
    assess_definition_binding,
)
from semantica_agent.modules.distillation.native_plan import Claim
from semantica_agent.modules.distillation.sql_variant_admission import PinnedZoneBCatalog
from semantica_agent.modules.distillation.topic_evidence import SourceSpan
from semantica_agent.modules.distillation.verified_variant_evidence import (
    ContributionKind,
    _grain_clause,
    _source_grain,
    verified_contributions,
)
from semantica_agent.modules.documents.semantic_extraction import Stage1Candidate


@pytest.mark.parametrize(
    "key",
    [
        "粒度",
        "业务粒度",
        "数据粒度",
        "统计粒度",
        "明细粒度",
        "主键粒度",
        "主粒度",
        "主粒度字段",
        "grain",
        "primary grain",
    ],
)
def test_explicit_grain_keys(key):
    assert _grain_clause(f"| {key} | 单条记录（col_k） |") == ["col_k"]
    assert _grain_clause(f"| {key} | `col_k`（不保证物理唯一） |") == ["col_k"]
    assert _grain_clause(f"| {key} | col_k, `col_k2` |") == ["col_k", "col_k2"]


@pytest.mark.parametrize(
    "line",
    [
        "明细粒度：每行代表一个明细项（`col_k`），不保证唯一",
        "主粒度字段：`col_k`",
        "统计粒度: (col_k)，需检查重复。",
        "业务粒度：单条记录（col_k），不保证物理唯一，需检查重复",
    ],
)
def test_explicit_grain_is_independent_of_uniqueness(line):
    assert _grain_clause(line) == ["col_k"]


@pytest.mark.parametrize(
    "line",
    [
        "分区字段：col_part",
        "分区粒度：col_p",
        "统计粒度：每行代表一条记录（col_k、col_b）",
        "| 字段 | col_k |",
        "| 粒度 | col_k | col_k2 |",
        "粒度：`col_k` 或 `col_k2`",
        "粒度：参考（col_k）",
        "粒度：不是 `col_k`",
        "明细粒度：每行代表一个明细项（col_k），另有 `col_val`",
        "粒度：col_k，待确认",
        "粒度：col_k +",
        "粒度：col_k，",
        "| 粒度 | `col_k`（不保证唯一）或 col_k2 |",
    ],
)
def test_ambiguous_or_unowned_grain_is_not_proof(line):
    assert not _grain_clause(line)


@pytest.mark.parametrize("text", ["统计粒度：col_k + col_b", "按 (col_k, col_b) 唯一"])
def test_explicit_composite_grain(text):
    assert _grain_clause(text) == ["col_k", "col_b"]


def test_inline_grain():
    assert _grain_clause("粒度：col_k；来源表 db_a.tbl_a") == ["col_k"]


def test_cut_grain_does_not_prove_a_prefix():
    assert not _source_grain("粒度：col_k", False, "粒度：col_k,col_k2")


TABLE = dict(
    table_fqn="hive.db_a.tbl_a",
    query_policy="queryable",
    columns=[dict(name=c) for c in ("col_k", "col_val", "col_b")],
    grain_candidates=["col_k"],
)
ROWS = ["| 指标名称 | 指标甲 |", "| 数据表 | `db_a.tbl_a` |", "| 物理字段 | `col_val` |"]
ANCHOR = dict(doc_id="d", version_id="v", section_id="s", start_line=1, end_line=3)
RECEIPT = dict(proposed_table_ref="db_a.tbl_a", proposed_column="col_val", b_column_verified=True)
OWNER = dict(
    name="group_a",
    ontology=[
        dict(concept="concept_a", identify_by=[], annotations=dict(semantica=dict(ref="concept:a")))
    ],
)


def definition(**changes):
    rule = Rule(
        statement_type="definition",
        target="指标甲",
        assertion="指标甲的定义。",
        business_domain="域甲",
        object="对象甲",
        applicable_scope="范围甲",
        effective_from=None,
        effective_to=None,
        grain="不适用",
        precision="不适用",
        unit="不适用",
        formula=None,
        conditions=[],
        exceptions=[],
    )
    return rule.model_copy(update=changes)


@pytest.mark.parametrize(
    "text",
    ["| 粒度 | col_k（不保证唯一） |", "明细粒度：每行代表一个明细项（`col_k`），不保证唯一"],
)
def test_verified_grain_retains_its_source(text):
    rule = definition(assertion=text)
    anchor = dict(ANCHOR, end_line=1, project_id="p", parser_version="v1")
    source = SimpleNamespace(
        anchor=anchor,
        fingerprint=evidence_fingerprint(anchor, text),
        rules=[dict(fingerprint=semantic_fingerprint(rule))],
    )
    claim = Claim(rule, sources=[source])
    span = SourceSpan(doc_id="d", version_id="v", start_line=1, end_line=1)
    records = verified_contributions(claim, document_text=text, document_lines={1: span})
    assert [(r.field, r.spans) for r in records if r.kind == ContributionKind.GRAIN] == [
        ("col_k", (span,))
    ]
    other = SourceSpan(doc_id="d", version_id="other", start_line=1, end_line=1)
    conflict = verified_contributions(claim, document_text=text, document_lines={1: other})
    assert not any(r.kind == ContributionKind.GRAIN for r in conflict)
    changed = verified_contributions(
        claim, document_text=text.replace("col_k", "col_b"), document_lines={}
    )
    assert not any(r.kind == ContributionKind.GRAIN for r in changed)


def test_verified_receipt_without_its_block_cannot_bind():
    assert (
        assess(anchor=dict(ANCHOR, end_line=1), receipts=[RECEIPT])
        == BindingOutcome.REVIEW_REQUIRED
    )
    peer = dict(ANCHOR, normalized_term="指标甲", mention_id="b", statement_type="definition")
    assert not project(end=1, peers=[peer])


def test_verified_catalog_metadata_must_match_the_short_declaration():
    item = dict(
        b_column_verified=True,
        verified_b_table_fqn=TABLE["table_fqn"],
        verified_b_column_name="col_val",
    )
    assert assess(receipts=[item]) == BindingOutcome.BOUND
    assert (
        assess(receipts=[dict(item, verified_b_column_name="col_b")])
        == BindingOutcome.REVIEW_REQUIRED
    )
    assert (
        assess(receipts=[dict(item, verified_b_table_fqn="hive.db_b.tbl_a")])
        == BindingOutcome.REVIEW_REQUIRED
    )


def project(
    rows=ROWS,
    *,
    end=3,
    kind="definition",
    tables=(TABLE,),
    peers=(),
    candidate_end=None,
    term="指标甲",
    **changes,
):
    mention = dict(ANCHOR, end_line=end, normalized_term=term, mention_id="a", statement_type=kind)
    item = Stage1Candidate(
        candidate_id="c",
        term=term,
        section_id="s",
        start_line=1,
        end_line=candidate_end or len(rows),
        summary="指标甲的定义。",
        proposed_table_ref="db_a.tbl_a",
        proposed_column="col_val",
    )
    index = CandidateIndex(dict(graph=[dict(zone="B", kind="table", payload=t) for t in tables]))
    index.load_document(
        dict(doc_id="d", version_id="v", mentions=[mention, *peers], candidates=[item.model_dump()])
    )
    enriched = index.enrich(mention, "\n".join(rows[:end]), full_lines=[dict(text=r) for r in rows])
    fp = semantic_fingerprint(definition(**changes))
    source = SimpleNamespace(mentions=[enriched], rules=[dict(fingerprint=fp, mention_ids=["a"])])
    return receipts_for([source], fp)


def assess(rows=ROWS, *, receipts=(), anchor=ANCHOR, tables=(TABLE,), missing=None, **changes):
    rule = definition(**changes)
    anchor = dict(anchor, project_id="p", parser_version="v1")
    source = SimpleNamespace(
        anchor=anchor, rules=[dict(fingerprint=semantic_fingerprint(rule), mention_ids=["a"])]
    )
    if 1 <= anchor["start_line"] <= anchor["end_line"] <= len(rows):
        text = "\n".join(rows[anchor["start_line"] - 1 : anchor["end_line"]])
        source.fingerprint = evidence_fingerprint(anchor, text)
    if missing == "section_id":
        del anchor[missing]
    elif missing:
        delattr(source, missing)
    claim = Claim(rule, sources=[source], mapping_evidence=list(receipts))
    catalog = PinnedZoneBCatalog.from_tables(tables, b_snapshot_ref="b")
    docs = {}
    decision = assess_definition_binding(
        docs, catalog, lambda pair: rows if pair == ("d", "v") else [], claim, OWNER, "concept:a"
    )
    if decision.outcome == BindingOutcome.BOUND:
        (mapping,) = [doc for path, doc in docs.items() if path.startswith("mappings/")]
        (binding,) = mapping["nonportable_extensions"][0]["data"]["bindings"]
        assert binding["ref"] == decision.ref
        assert len(binding["fields"]) == 1 and binding["fields"][0].endswith(".col_val")
    else:
        assert not docs
    return decision.outcome


@pytest.mark.parametrize("end", [1, 3])
def test_verified_candidate_reaches_exact_definition(end):
    receipts = project(end=end)
    assert len(receipts) == 1 and receipts[0].items() >= RECEIPT.items()
    assert assess(receipts=receipts, anchor=dict(ANCHOR, end_line=end)) == BindingOutcome.BOUND


@pytest.mark.parametrize(
    "rows",
    [
        ROWS,
        ["| 名称 | 指标甲 |", "| 指标字段 | col_val |", "| 来源表 | db_a.tbl_a |"],
        ["| 概念名称 | 指标甲 |", ROWS[1], "| 字段 | col_val |"],
    ],
)
def test_owning_verified_metadata_also_supports_display_label(rows):
    assert (
        assess(rows, receipts=project(rows), target="甲", display_label="指标甲")
        == BindingOutcome.BOUND
    )


@pytest.mark.parametrize("kind", ["formula", "filter", "exception", "reference"])
def test_other_mentions_do_not_acquire_receipts(kind):
    assert not project(kind=kind)
    assert assess(statement_type=kind, receipts=[RECEIPT]) == BindingOutcome.REVIEW_REQUIRED


@pytest.mark.parametrize(
    "rows",
    [
        ["| 名称 | 指标乙 |", *ROWS[1:]],
        [*ROWS[:2], "| 字段 | col_val,col_b |"],
        [*ROWS[:2], "| 字段 | col_val * col_b |"],
        [*ROWS, "| 公式 | col_val + col_b |"],
        [*ROWS, "| 字段 | col_b |"],
        [ROWS[0], "", *ROWS[1:]],
    ],
)
def test_misowned_or_ambiguous_metadata_cannot_bind_an_operand(rows):
    assert project(rows, end=len(rows)) == [dict(physical_mapping_blocked=True)]
    assert (
        assess(rows, receipts=[RECEIPT], anchor=dict(ANCHOR, end_line=len(rows)))
        == BindingOutcome.REVIEW_REQUIRED
    )


@pytest.mark.parametrize(
    "tables",
    [
        (dict(TABLE, query_policy="denied"),),
        (TABLE, dict(TABLE, table_fqn="other.db_a.tbl_a")),
        (dict(TABLE, columns=[dict(name="col_k")]),),
    ],
)
def test_only_unique_authorized_physical_matches(tables):
    assert project(tables=tables) == [dict(physical_mapping_blocked=True)]
    assert assess(tables=tables, receipts=[RECEIPT]) == BindingOutcome.REVIEW_REQUIRED


def test_coordinates_and_claim_identity_are_required():
    receipts = project(end=1)
    for anchor in (
        dict(ANCHOR, start_line=0),
        dict(ANCHOR, end_line=4),
        dict(ANCHOR, end_line=1, section_id="other"),
        dict(ANCHOR, version_id="other"),
    ):
        assert assess(receipts=receipts, anchor=anchor) == BindingOutcome.REVIEW_REQUIRED
    assert (
        assess(receipts=[dict(RECEIPT, proposed_column="col_b")]) == BindingOutcome.REVIEW_REQUIRED
    )
    assert assess(receipts=[RECEIPT], formula="col_val + col_b") == BindingOutcome.REVIEW_REQUIRED
    assert (
        assess(receipts=[RECEIPT], assertion="指标甲 = col_val + col_b")
        == BindingOutcome.REVIEW_REQUIRED
    )
    assert (
        assess(["指标甲的定义。"], anchor=dict(ANCHOR, end_line=1)) == BindingOutcome.NOT_REQUIRED
    )


def test_no_binding_or_document():
    assert assess([]) == BindingOutcome.NOT_REQUIRED
    assert assess([], receipts=[RECEIPT]) == BindingOutcome.REVIEW_REQUIRED


@pytest.mark.parametrize("missing", ["section_id", "fingerprint", "rules"])
def test_missing_source_proof(missing):
    assert assess(receipts=project(), missing=missing) == BindingOutcome.REVIEW_REQUIRED


def test_duplicate_owners_cannot_recover_from_raw_rows():
    peer = dict(ANCHOR, normalized_term="指标甲", mention_id="b", statement_type="definition")
    receipts = project(peers=[peer])
    assert not receipts
    assert assess(receipts=receipts) == BindingOutcome.REVIEW_REQUIRED


@pytest.mark.parametrize("name", ["对象甲", "指标甲 CNY"])
def test_rule_name_variants(name):
    rows = [f"| 指标名称 | {name} |", *ROWS[1:]]
    receipts = project(rows, term=name.split()[0], unit="CNY")
    assert assess(rows, receipts=receipts, unit="CNY") == BindingOutcome.BOUND
    assert (
        assess(rows, receipts=[RECEIPT], object="对象乙", unit="不适用")
        == BindingOutcome.REVIEW_REQUIRED
    )


@pytest.mark.parametrize("operator", list("×÷−+-*/="))
def test_assertion_cannot_select_operand(operator):
    assert (
        assess(receipts=[RECEIPT], assertion=f"指标甲为 col_val {operator} col_b")
        == BindingOutcome.REVIEW_REQUIRED
    )


@pytest.mark.parametrize(
    "text",
    [
        "指标甲 = db_a.tbl_a.col_val + col_b",
        "指标乙对应 db_a.tbl_a 的 col_val。指标甲仅引用指标乙。",
        "指标甲对应 db_a.tbl_a 的 col_val 或 col_b",
        "指标甲使用 db_a.tbl_a，条件 col_val > 0",
        "指标甲对应 db_a.tbl_a 的 col_val × col_b",
        "指标甲指 col_val × col_b。来源表 db_a.tbl_a，字段 col_val。",
        "指标甲和 db_a.tbl_a 以及 col_val。",
    ],
)
def test_prose_requires_direct_mapping(text):
    assert project([text], end=1) == [dict(physical_mapping_blocked=True)]
    assert (
        assess([text], receipts=[RECEIPT], anchor=dict(ANCHOR, end_line=1))
        == BindingOutcome.REVIEW_REQUIRED
    )


@pytest.mark.parametrize("end", [1, 3])
@pytest.mark.parametrize(
    "extra",
    [
        "| 公式 | col_val + col_b |",
        "| 字段 | col_b |",
        "| 条件 | col_b > 0 |",
        "| 来源表 | db_a.tbl_b |",
    ],
)
def test_truncated_definition(end, extra):
    rows = [*ROWS, extra]
    receipts = project(rows, end=end, candidate_end=3)
    assert receipts == [dict(physical_mapping_blocked=True)]
    anchor = dict(ANCHOR, end_line=end)
    assert assess(rows, receipts=project(end=end), anchor=anchor) == BindingOutcome.REVIEW_REQUIRED
    assert (
        assess([*ROWS, "", extra], receipts=project(end=end), anchor=anchor) == BindingOutcome.BOUND
    )


def test_filter_receipt_requires_an_independent_direct_binding():
    receipt = dict(RECEIPT, proposed_predicate="col_val > 0")
    anchor = dict(ANCHOR, end_line=1)
    predicate_only = ["指标甲使用 db_a.tbl_a，条件 col_val > 0"]
    direct = ["指标甲对应 db_a.tbl_a 的 col_val，条件 col_val > 0"]
    assert (
        assess(predicate_only, receipts=[receipt], anchor=anchor) == BindingOutcome.REVIEW_REQUIRED
    )
    assert assess(direct, receipts=[receipt], anchor=anchor) == BindingOutcome.BOUND


def test_verified_receipt_on_a_standalone_label_requires_exact_source():
    anchor = dict(ANCHOR, end_line=1)
    label = "对象甲属性"
    assert (
        assess([label], receipts=[RECEIPT], anchor=anchor, assertion=label) == BindingOutcome.BOUND
    )
    for text in ["对象乙属性", "对象甲引用对象乙", "对象甲 col_val", "对象甲属性 | col_val"]:
        assert (
            assess([text], receipts=[RECEIPT], anchor=anchor, assertion=text)
            == BindingOutcome.REVIEW_REQUIRED
        )
    assert (
        assess([label], receipts=[RECEIPT], anchor=anchor, assertion="对象甲")
        == BindingOutcome.REVIEW_REQUIRED
    )
    assert assess([label], anchor=anchor, assertion=label) == BindingOutcome.NOT_REQUIRED


def test_direct_prose_can_still_bind():
    rows = ["指标甲对应 db_a.tbl_a 的 col_val。"]
    receipts = project(rows, end=1)
    assert assess(rows, receipts=receipts, anchor=dict(ANCHOR, end_line=1)) == BindingOutcome.BOUND


def test_malformed_extended_candidate_requires_review():
    rows = [*ROWS[:2], "| 字段 | col_val / col_b |"]
    receipts = project(rows, end=1)
    assert receipts == [dict(physical_mapping_blocked=True)]
    assert (
        assess(rows, receipts=receipts, anchor=dict(ANCHOR, end_line=1))
        == BindingOutcome.REVIEW_REQUIRED
    )
