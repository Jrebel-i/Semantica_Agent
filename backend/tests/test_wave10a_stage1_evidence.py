import pytest
from test_stage1_adaptive_execution import receipts
from test_stage1_obligation_repair import mixed, resume, stop_after_retry, warehouse_project
from test_stage1_semantic_v2 import env as env
from test_stage1_semantic_v2 import extraction
from test_stage1_wave_b import span

from semantica_agent.modules.documents import semantic_migration as migration
from semantica_agent.modules.documents.semantic_extraction import (
    MAPPING_FIELDS,
    REDACTED_MAPPING,
    Stage1Candidate,
    Stage1ExtractResponse,
    _matches_mapping,
    redaction_tokens,
    trace_defects,
)
from semantica_agent.semantic_audit.contracts import SourceAuditVerdict, SourceObligationInventory

P = "x <= F('<time>', '%Y-%m-%d %H:%M:%S')"
NOTE = "时间筛选(值仅示例)"
INLINE = "时间筛选，值仅示例。"
ROW = f"| {P} | {NOTE} |"
DRIFT = "FORMULA_OR_UNIT_DRIFT"


def claim(summary, *conditions):
    item = extraction(summary)[1].mentions[0]
    item.statement_type = "filter"
    item.conditions = list(conditions)
    return item


def defects(source, *items, kind="FILTER", polarity="REQUIRED", literal=None, anchor=None):
    claims = {f"m{i}": item for i, item in enumerate(items)}
    inventory = SourceObligationInventory(
        source_id="s",
        obligations=[
            dict(
                id="o", source_span=source, kind=kind, polarity=polarity, value_or_operator=literal
            )
        ],
    )
    vote = SourceAuditVerdict(
        source_id="s",
        verdict="PASS",
        dispositions=[dict(obligation_id="o", disposition="COVERED", claim_ids=list(claims))],
    )
    evidence = {"o": anchor} if anchor else None
    return {d.code for d in trace_defects(inventory, vote, claims, evidence_by_id=evidence)}


@pytest.mark.parametrize("delimiter", [";", "；", ",", "，", " ", "(", "（"])
def test_inline_expression_with_faithful_annotation(delimiter):
    closing = {"(": ")", "（": "）"}.get(delimiter, "")
    assert not defects(ROW, claim(P + delimiter + INLINE[:-1] + closing + "。"))


@pytest.mark.parametrize(
    "fields", [(ROW,), (INLINE, P), (P, NOTE), ("x", P, INLINE), ("x", P + "; " + INLINE)]
)
def test_expression_and_annotation_in_typed_fields(fields):
    assert not defects(ROW, claim(*fields))


@pytest.mark.parametrize(
    "before,after",
    [
        ("%Y", "%y"),
        ("%Y", "%Ｙ"),
        ("<time>", "<TIME>"),
        ("<time>", "<ｔime>"),
        ("%H", "%h"),
        ("%M", "%m"),
        ("%S", "%s"),
    ],
)
def test_expression_preserves_quoted_bytes(before, after):
    assert DRIFT in defects(ROW, claim(INLINE, P.replace(before, after)))


@pytest.mark.parametrize(
    "changed",
    [
        P + " OR z",
        P + " AND extra",
        f"NOT ({P})",
        P.replace("<=", "<"),
        P.split(" <= ")[1] + " >= x",
        P + " + 1",
        P + "; " + INLINE + " OR z",
    ],
)
def test_expression_rejects_extra_boolean_branch(changed):
    assert DRIFT in defects(ROW, claim(INLINE, changed))


@pytest.mark.parametrize(
    "summary,changed",
    [
        (P + "；" + INLINE, P.replace("%Y", "%y")),
        (P + "；" + INLINE, P.replace("<=", "<")),
        (P + "；" + INLINE, f"NOT ({P})"),
        (ROW, P + " OR z"),
        (ROW, P + " AND extra"),
    ],
)
def test_faithful_field_cannot_mask_contradiction(summary, changed):
    assert DRIFT in defects(ROW, claim(summary, changed))
    assert DRIFT in defects(ROW, claim(summary), claim(INLINE, changed))


def test_predicate_contradiction_in_other_fields():
    item = claim(ROW, "other = 'unrelated'")
    assert not defects(ROW, item)
    item.applicable_scope = P.replace("<=", "<")
    assert DRIFT in defects(ROW, item)
    item.applicable_scope = ""
    item.exceptions = [P.replace("%Y", "%y")]
    assert DRIFT in defects(ROW, item)


def test_same_operand_can_have_distinct_supported_rows():
    source = "| y = 'ABC' | first |\n| y = 'DEF' | second |"
    assert not defects(source, claim("first", "y = 'ABC'"), claim("second", "y = 'DEF'"))
    assert DRIFT in defects(source, claim(source, "y LIKE 'ABC'"))
    assert DRIFT in defects(source, claim(source, "'abc' = y"))


def test_predicate_coverage_requires_the_source_line():
    other = P.replace("x", "y")
    source = ROW + f"\n| {other} | other note |"
    anchor = span("s", source, start_line=53)
    first, second = claim(INLINE, P), claim("other note", other)
    first.start_line = first.end_line = 53
    second.start_line = second.end_line = 54
    assert not defects(source, first, second, anchor=anchor)
    first.start_line = first.end_line = 54
    second.start_line = second.end_line = 53
    assert DRIFT in defects(source, first, second, anchor=anchor)


@pytest.mark.parametrize(
    "predicate",
    [P, "day_num <= STR_TO_TIME('<time>', '%Y-%m-%d %H:%M:%S')", "x <= F('A', 1)", "y = 'ABC'"],
)
def test_single_cell_quoted_predicate(predicate):
    source = f"| {predicate} |"
    assert not defects(source, claim(predicate))
    assert DRIFT in defects(source, claim(predicate.replace("%Y", "%y").replace("A", "a")))
    assert DRIFT in defects(source, claim(predicate + " OR z"))


def test_second_literal_comparison_is_required():
    source = ROW + "\n| y = 'ABC' | missing |"
    assert DRIFT in defects(source, claim(INLINE, P))
    assert not defects(source, claim(INLINE, P), claim("missing", "y = 'ABC'"))


def test_markdown_inside_quoted_literal_stays_raw():
    source = ROW.replace("<time>", "*a*")
    assert not defects(source, claim(INLINE, P.replace("<time>", "*a*")))
    assert DRIFT in defects(source, claim(INLINE, P.replace("<time>", " a ")))


def test_inline_code_and_redundant_fields_preserve_the_whole_predicate():
    assert not defects(ROW, claim(f"`{P}`; {INLINE}"))
    assert DRIFT in defects(ROW, claim(f"{P}; {INLINE}", P + " OR z"))


def test_exact_terminal_punctuation_in_annotation():
    source = ROW.replace(NOTE, "Note.")
    assert not defects(source, claim("Note.", P))
    assert not defects(source, claim(P + "; Note."))


def test_conjunct_and_executable_annotation_are_required():
    assert DRIFT in defects(ROW.replace(P, P + " AND z"), claim(INLINE, P))
    assert DRIFT in defects(ROW, claim(P))
    source = ROW.replace(NOTE, "G (a, b)")
    assert not defects(source, claim(P + "; G (a, b)"))
    assert DRIFT in defects(source, claim(P + "; G: a, b"))
    assert DRIFT in defects(ROW.replace(NOTE, "10%"), claim("10", P))


def test_expression_annotation_cannot_cross_rows():
    assert DRIFT in defects(ROW, claim("other", P), claim(INLINE))
    assert DRIFT in defects(ROW, claim(P + "; other"), claim(INLINE))


def test_multiple_expression_rows_require_individual_coverage():
    second = P.replace("x", "y")
    source = ROW + f"\n| {second} | other note |"
    assert not defects(source, claim(INLINE, P), claim("other note", second))
    assert DRIFT in defects(source, claim(INLINE, P))
    assert DRIFT in defects(source, claim("other note", P), claim(INLINE, second))


@pytest.mark.parametrize("literal", [r"a\|b", "a|b"])
def test_escaped_pipe_and_inline_code_boundaries(literal):
    predicate = P.replace("<time>", literal)
    cell = predicate if "\\" in literal else f"`{predicate}`"
    source = f"| `a|b` | {cell} | {NOTE} |"
    assert not defects(source, claim(INLINE, predicate))
    assert DRIFT in defects(source, claim(INLINE, predicate.replace("%Y", "%y")))
    assert DRIFT in defects(source, claim(predicate))


@pytest.mark.parametrize("placeholder", ["—", "-", "N/A", ""])
@pytest.mark.parametrize("kind,polarity", [("NEGATION", "REQUIRED"), ("FILTER", "EXCLUDED")])
def test_placeholder_does_not_assert_polarity(placeholder, kind, polarity):
    source = f"| alpha | ✅ | {placeholder} |"
    assert not defects(source, claim("alpha ✅"), kind=kind, polarity=polarity)
    assert not defects(
        source, claim("alpha ✅"), kind=kind, polarity=polarity, literal=placeholder or None
    )
    assert "NEGATION_INVERSION" in defects(source, claim("NOT alpha"), kind=kind, polarity=polarity)


def test_multiple_neutral_placeholder_rows():
    source = "| alpha | — |\n| beta | — |"
    assert not defects(source, claim("alpha"), claim("beta"), kind="NEGATION")


@pytest.mark.parametrize(
    "summary,scope",
    [
        ("alpha unrestricted", ""),
        ("alpha absent", ""),
        ("alpha applies to all", ""),
        ("alpha 无限制", ""),
        ("alpha", "all"),
        ("alpha", "全部"),
    ],
)
def test_placeholder_cannot_authorize_new_assertions(summary, scope):
    item = claim(summary)
    item.applicable_scope = scope
    assert "NEGATION_INVERSION" in defects("| alpha | — |", item, kind="NEGATION")


def test_placeholder_does_not_cancel_an_independent_verifier_defect():
    from semantica_agent.semantic_audit.contracts import SemanticAuditResponse
    from semantica_agent.semantic_audit.policy import evaluate_quorum

    source = "| alpha | — |"
    assert not defects(source, claim("alpha"), kind="NEGATION")
    vote = SourceAuditVerdict(
        source_id="s",
        verdict="FAIL_REPAIRABLE",
        defects=[dict(code="NEGATION_INVERSION", severity="SUBSTANTIVE", quote=source)],
    )
    decision = evaluate_quorum(
        ["s"], {"v": SemanticAuditResponse(verdicts=[vote])}, required_verifiers=["v"]
    )
    assert decision.repairable_source_ids == {"s"}
    assert decision.defects_by_source["s"] == vote.defects


@pytest.mark.parametrize("negative", ["未检测", "不包含", "NOT alpha", "alpha != beta"])
def test_explicit_negative_and_unknown_remain_distinct(negative):
    source = f"| {negative} | — |"
    assert not defects(source, claim(negative), kind="NEGATION")
    assert "NEGATION_INVERSION" in defects(source, claim("alpha"), kind="NEGATION", literal="—")
    assert "NEGATION_INVERSION" in defects("| alpha | beta |", claim("alpha"), kind="NEGATION")
    spans, response = extraction(source)
    response.mentions[0].unresolved_terms = ["alpha"]
    assert "UNRESOLVED_REFERENCE" in {
        d.code for d in response.deterministic(spans)[spans[0].source_id]
    }


TABLE = "schema.relation"
COLUMN = "attribute_x"


def sanitize(start=53, end=54, *, table=TABLE, evidence=TABLE, blocked=(), predicate=None):
    source = span(text=f"| {COLUMN} |\n| {evidence} |", start_line=53)
    candidate = Stage1Candidate(
        candidate_id="c",
        term="item",
        summary="item",
        section_id="section",
        start_line=start,
        end_line=end,
        proposed_table_ref=table,
        proposed_column=COLUMN,
        proposed_predicate=predicate,
    )
    candidate._blocked_fields = blocked
    response = Stage1ExtractResponse(mentions=[], candidates=[candidate], source_coverage=[])
    rows, errors, private = response.sanitize([source], "warehouse")
    if errors:
        assert errors[0]["code"] == "FABRICATED_MAPPING_BLOCKED"
        assert rows[0]["physical_mapping_blocked"]
        assert not set(rows[0]).intersection(MAPPING_FIELDS)
        assert all(getattr(candidate, key) is None for key in MAPPING_FIELDS)
    else:
        assert rows[0]["proposed_table_ref"] == table and rows[0]["proposed_column"] == COLUMN
    return candidate._blocked_fields, private


def test_mapping_requires_complete_candidate_anchor():
    assert sanitize(53, 53) == (("proposed_table_ref",), {TABLE})
    assert sanitize(54, 54) == (("proposed_column",), {COLUMN})
    assert sanitize() == ((), set())


@pytest.mark.parametrize(
    "table,evidence",
    [
        ("`schema.relation`", TABLE),
        (TABLE, "`schema.relation`"),
        ("`schema`.`relation`", "`SCHEMA.RELATION`"),
    ],
)
def test_mapping_whole_value_backticks(table, evidence):
    assert sanitize(table=table, evidence=evidence) == ((), set())


@pytest.mark.parametrize(
    "table",
    [
        "`catalog.schema.relation`",
        "other.relation",
        "schema.relat",
        "schema.relation2",
        "`schema.relation`x",
    ],
)
def test_mapping_rejects_absent_qualifier(table):
    assert sanitize(table=table) == (("proposed_table_ref",), {table})


@pytest.mark.parametrize(
    "evidence,table,allowed",
    [
        ("`schema.table`", "schema.table", True),
        ("schema.table", "`schema.table`", True),
        ("`schema`.`table`", "schema.table", True),
        ("`hive.air_dw`.`orders`", "hive.air_dw.orders", False),
        ("`hive`.`air_dw.orders`", "hive.air_dw.orders", False),
        ("`hive`.`air_dw.orders`", "`air_dw.orders`", False),
        ("hive.air_dw.orders", "`hive.air_dw`.orders", False),
    ],
)
def test_mapping_preserves_sql_segment_boundaries(evidence, table, allowed):
    from copy import deepcopy

    from test_migration_candidate_evidence import CANDIDATE, MANIFEST, read

    manifest = deepcopy(MANIFEST)
    name = "schema.table" if allowed else "hive.air_dw.orders"
    manifest["graph"][0].update(id="table:" + name)
    manifest["graph"][0]["payload"]["table_fqn"] = name
    result = read(
        [dict(CANDIDATE, proposed_table_ref=table)], manifest=manifest, text=f"{evidence} client_os"
    )
    [candidate] = result["physical_candidates"]
    assert candidate.get("b_column_verified", False) is allowed
    assert candidate.get("physical_mapping_blocked", False) is not allowed
    assert _matches_mapping(table, evidence, identifier=True) is allowed


@pytest.mark.parametrize(
    "echo",
    [
        "`schema.relation`",
        "`schema`.`relation`",
        "schema.relation",
        "schema",
        "fake.`schema.relation`",
        "fake . `schema.relation`",
        "`schema.relation`.extra",
        "`schema.relation` . extra",
    ],
)
def test_quoted_echo_requires_the_complete_local_identifier(echo):
    quoted = f"`{TABLE}`"
    tokens = [redaction_tokens("0" * 16, {quoted})]
    row = dict(lines=[1, 1], term=echo)
    clean = migration._redact_row(row, span("s", quoted, start_line=1), set(), tokens)
    assert clean["term"] == (echo if echo.replace("`", "") == TABLE else REDACTED_MAPPING)
    trailing = migration._redact_row(
        dict(lines=[1, 1], term=f"{quoted}."), span("s", quoted, start_line=1), set(), tokens
    )
    assert trailing["term"] == f"{quoted}."


def test_round2_predicate_and_placeholder_isolation():
    p2 = P.replace("%Y", "%y")
    src = f"| {P} | 时间筛选(值仅示例) |\n| {p2} | 时间筛选(值仅示例) |"
    c1 = claim(P + "；" + INLINE, p2)
    c1.start_line = c1.end_line = 18
    c2 = claim(p2 + "；" + INLINE)
    c2.start_line = c2.end_line = 19
    assert "FORMULA_OR_UNIT_DRIFT" in defects(src, c1, c2, anchor=span("s", src, start_line=18))

    s_bt = "| `status` = 'PAID' |"
    assert not defects(s_bt, claim("`status` = 'PAID'"))
    assert "FORMULA_OR_UNIT_DRIFT" in defects(s_bt, claim("`status` = 'paid'"))
    assert "FORMULA_OR_UNIT_DRIFT" in defects(s_bt, claim("`status` = 'PAID' OR z"))
    expr_bt = "`day_num` <= STR_TO_TIME('<time>', '%Y-%m-%d %H:%M:%S')"
    assert not defects(ROW.replace(P, expr_bt), claim(expr_bt + "；" + INLINE))
    assert not defects(ROW.replace(P, expr_bt), claim(INLINE, expr_bt))
    assert not defects(ROW + " |", claim(P + "；" + INLINE))

    ph_src = "| alpha | — |\n| beta | all |"
    f1, f2 = claim("alpha"), claim("beta")
    f1.start_line = f1.end_line = 53
    f2.start_line = f2.end_line = 54
    f1.applicable_scope = "all"
    f2.applicable_scope = "all"
    assert "NEGATION_INVERSION" in defects(
        ph_src, f1, f2, kind="NEGATION", anchor=span("s", ph_src, start_line=53)
    )
    f1.applicable_scope = ""
    assert not defects(ph_src, f1, f2, kind="NEGATION", anchor=span("s", ph_src, start_line=53))


def test_rejected_mapping_sibling_restriction_provenance():
    prior = ("proposed_table_ref",)
    assert sanitize(table=None, blocked=prior) == (prior, set())
    assert sanitize(blocked=prior, predicate="a = b") == (
        prior + ("proposed_predicate",),
        {"a = b"},
    )
    assert sanitize(53, 53, blocked=prior) == (prior, {TABLE})


@pytest.mark.parametrize("proposed", [TABLE, f"`{TABLE}`"])
def test_repeated_subject_redaction_across_nine_sources(proposed):
    _, private = sanitize(53, 53, table=proposed)
    tokens = [redaction_tokens("0" * 16, private)]
    for line in range(1, 10):
        evidence = TABLE if line in (2, 8) else "other"
        source = span(f"s{line}", evidence, start_line=line)
        row = dict(lines=[line, line], term=TABLE, claim=COLUMN)
        clean = migration._redact_row(row, source, set(), tokens)
        assert clean["term"] == (TABLE if evidence == TABLE else REDACTED_MAPPING)
        assert clean["claim"] == COLUMN


def test_fabricated_mapping_survives_failed_repair_and_resume(env, monkeypatch):
    warehouse_project(env)
    attempts = 0

    def transform(stage, model, payload, answer):
        nonlocal attempts
        if stage == "extract":
            answer["sources"][1]["claims"][0]["claim"] = TABLE
        if stage == "repair":
            attempts += 1
            if attempts == 1:
                answer["patches"][0].update(
                    target_ids=["t99"],
                    add_candidates=[
                        dict(term="item", summary="item", lines=[2, 2], proposed_table_ref=TABLE)
                    ],
                )

    with monkeypatch.context() as patch:
        stop_after_retry(patch)
        task, audit = mixed(env, "PASS", transform=transform)
    assert audit is None and attempts == 1
    task, audit = resume(env, task)
    first, retry = [p for stage, _, p in env[2].requests if stage == "repair"]
    assert TABLE in str(first["current"]) and TABLE not in str(retry)
    assert attempts == 2 and task["stage"] == "verify_warning"
    assert TABLE not in str((task, audit, receipts(env)))
