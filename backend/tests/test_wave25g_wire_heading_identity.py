import pytest
from test_semantic_wire_v3 import frozen_source

from semantica_agent.modules.distillation import semantic_wire as wire
from semantica_agent.modules.distillation.semantic_verify import materialize_stage2_extract_v3
from semantica_agent.semantic_audit.contracts import SemanticAuditResponse, SourceAuditVerdict
from semantica_agent.semantic_audit.policy import evaluate_quorum


def heading(text, term="指标甲", *, target="指标甲", **kwargs):
    source = frozen_source(text, **kwargs)
    if target is not None:
        source["target"] = target
    source["mentions"][0]["normalized_term"] = term
    return source


def pending(*sources, target="指标甲"):
    rows = [dict(source_id=s["id"], reason="仅有标题") for s in sources]
    return materialize_stage2_extract_v3(target, sources, dict(claims=[], pending=rows))


@pytest.mark.parametrize(
    "body", ["口径变体：指标甲", "指标变体: 指标甲", "指标：指标甲", "主题:指标甲", "指标甲"]
)
def test_identity_reaches_both_auditors_with_exact_evidence(body):
    source = heading(f"# {body}", first=31)
    key = source["id"]
    index = wire.Stage2EvidenceIndex([source])
    blind = index.source_payload(source, blind=True)
    assert "mentions" not in blind
    batch = pending(source)
    assert len(batch.core_definitions) == 1
    claim = batch.core_definitions[0]
    assert claim.quote == source["text"]
    assert claim.mention_ids == ["persistent"]
    assert claim.rule.formula is None and not batch.physical_evidence
    assert batch.source_coverage[0].rule_ids == [claim.id]
    assert not batch.source_coverage[0].pending_reason
    for role in ("v1", "v2"):
        rows, aliases, evidence = wire.candidate_payload(
            index, [source], batch.model_dump(), [], role
        )
        assert aliases[key] == {"r1": claim.id}
        assert evidence[key, claim.id].text == source["text"]
        assert "pending" not in rows[0]
        assert rows[0]["claims"] == [
            dict(
                id="r1",
                lines=[31, 31],
                mention_ids=["u1"],
                rule=dict(
                    target="指标甲",
                    object="指标甲",
                    assertion=body,
                    statement_type="definition",
                    business_domain="指标甲",
                    applicable_scope="指标甲",
                ),
            )
        ]
    assert index.source_payload(source, blind=True) == blind


@pytest.mark.parametrize("second", ["PASS", None, "FAIL_BLOCKING"])
def test_recovered_identity_requires_two_passing_votes(second):
    batch = pending(heading("# 指标甲"))
    key = batch.core_definitions[0].source_id

    def vote(verdict):
        return SemanticAuditResponse(verdicts=[SourceAuditVerdict(source_id=key, verdict=verdict)])

    votes = {"v1": vote("PASS")}
    if second:
        votes["v2"] = vote(second)
    decision = evaluate_quorum(batch.grouped(), votes, required_verifiers=("v1", "v2"))
    assert decision.accepted_source_ids == ({key} if second == "PASS" else set())
    assert decision.blocking_source_ids == (set() if second == "PASS" else {key})


@pytest.mark.parametrize(
    "text",
    [
        "## 指标甲",
        "指标甲",
        "# 指标乙",
        "# 指标甲\n正文",
        "# 指标甲\n",
        "# 指标甲：指标甲",
        "# 排除：指标甲",
        "# 若甲：指标甲",
        "# 指标：指标甲：指标乙",
        "# 表：db_a.tbl_a",
        "# col_a：指标甲",
    ],
)
def test_non_identity_preserves_pending(text):
    batch = pending(heading(text))
    assert not batch.core_definitions
    assert batch.source_coverage[0].pending_reason == "仅有标题"


@pytest.mark.parametrize(
    "term",
    [
        "db_a.tbl_a", "col_a", "FOO-BAR-001", "排除指标甲", "如果甲", "甲+乙", "甲=乙",
        "Not Alpha", "甲乘以乙", "A divided by B", "达到10次时", "out of scope", "甲 或 乙",
        "甲与乙", "甲之和", "甲超过10", "A times B", "A before B", "A nor B", "甲不计入",
        "甲 = 甲 + 乙", "甲 > 10", "甲 或者 乙", "A between 1 and 2", "甲且乙",
    ],
)
@pytest.mark.parametrize("level", [1, 2])
def test_even_exact_match_requires_nominal_target(term, level):
    if level == 1:
        title = heading(f"# {term}", term, target=term)
        assert not pending(title, target=term).core_definitions
        return
    source = section(f"## {term}")
    source["target"] = source["mentions"][0]["normalized_term"] = term
    assert not normalized_claim(source, target=term)["core_definitions"]


def test_empty_claims_require_an_authoritative_case_sensitive_target():
    source = heading("# XQZ", "XQZ", target=None)
    raw = wire.Stage2ExtractWireV3(claims=[], pending=[dict(source_id=source["id"], reason="待定")])
    index = wire.Stage2EvidenceIndex([source])
    assert not pending(source, target="xqz").core_definitions
    assert not wire.normalize_extract(raw, index)["core_definitions"]
    assert wire.normalize_extract(raw, index, target="XQZ")["core_definitions"]
    indexed = wire.Stage2EvidenceIndex([source], target="XQZ")
    assert wire.normalize_extract(raw, indexed)["core_definitions"]
    result, _ = wire.normalize_extract_with_validation(raw, indexed, target="xqz")
    assert not result["core_definitions"]
    assert result["source_coverage"][0]["pending_reason"] == "待定"


def test_fragment_ambiguity_and_duplicates_stay_pending():
    source = heading("# 指标甲")
    assert not pending(source, heading("# 指标：指标甲", first=8)).core_definitions
    assert not pending(heading("# 指标甲", offset=0)).core_definitions
    source["mentions"].append(dict(mention_id="m2", normalized_term="指标乙"))
    assert not pending(source).core_definitions
    assert not pending(heading("# 指标甲", None, target=None)).core_definitions


def claim_for(source, **fields):
    rule = dict(
        target="指标甲",
        object="指标甲",
        statement_type="definition",
        assertion="原文甲",
        business_domain="主题甲",
        applicable_scope="未说明",
    )
    rule.update(fields)
    return dict(source_id=source["id"], lines=source["anchor"]["start_line"], rule=rule)


def normalized_claim(source, **fields):
    raw = wire.Stage2ExtractWireV3(claims=[claim_for(source, **fields)])
    return wire.normalize_extract(raw, wire.Stage2EvidenceIndex([source]))


def extract(source, **fields):
    raw = dict(claims=[claim_for(source, **fields)])
    return materialize_stage2_extract_v3("指标甲", [source], raw)


def test_existing_claim_and_explicit_scope_survive():
    source = heading("# 指标甲")
    batch = extract(source, applicable_scope="范围甲")
    assert [c.rule.assertion for c in batch.core_definitions] == ["原文甲"]
    assert batch.core_definitions[0].rule.applicable_scope == "范围甲"


def section(*titles):
    source = frozen_source("主题甲 原文甲", first=35)
    source["readonly_context"] = {"heading_path": [[n, t] for n, t in enumerate(titles, 30)]}
    return source


@pytest.mark.parametrize("label", ["无界项类", "不定项类", "非标类别", "未完项类", "除杂项类"])
def test_explicit_scope_preserves_lexical_morphemes(label):
    batch = extract(section(f"## {label}"), applicable_scope=label)
    assert batch.core_definitions[0].rule.applicable_scope == label


@pytest.mark.parametrize("title", ["# 排除所有", "## 除外说明", "## 不适用范围"])
def test_explicit_exclusion_echo_is_rejected(title):
    assert not extract(section(title), applicable_scope=title.split()[1]).core_definitions


@pytest.mark.parametrize(
    "titles, hint",
    [
        (("## 当甲时",), "甲"),
        (("## 甲 + 乙",), "甲"),
        (("## 仅限丙类",), "丙类"),
        (("# 排除所有", "## 章节甲"), "章节甲"),
        (("# 不适用范围", "## 章节甲"), "章节甲"),
        (("# 除外说明", "## 章节甲"), "章节甲"),
    ],
)
def test_inherited_scope_requires_safe_complete_heading(titles, hint):
    source = frozen_source("原文乙", first=35)
    source["readonly_context"] = section(*titles)["readonly_context"]
    source["mentions"][0]["applicable_scope"] = hint
    if len(titles) == 1:
        payload = wire.Stage2EvidenceIndex([source]).source_payload(source)
        assert "applicable_scope" not in payload["mentions"][0]
    assert not extract(source).core_definitions
    owned = frozen_source(f"主题甲 原文甲 {hint}", first=35)
    owned["readonly_context"] = source["readonly_context"]
    owned["mentions"][0]["applicable_scope"] = hint
    assert extract(owned).core_definitions[0].rule.applicable_scope == hint


def test_nominal_section_cannot_supply_a_clipped_scope_or_missing_domain():
    source = section("## 章节乙")
    source["mentions"][0].update(applicable_scope="乙", business_domain="章节乙")
    assert not extract(source).core_definitions
    claim = claim_for(source, applicable_scope="章节乙")
    del claim["rule"]["business_domain"]
    batch = materialize_stage2_extract_v3("指标甲", [source], dict(claims=[claim]))
    assert batch.source_coverage[0].pending_reason == wire.UNRESOLVED_CONTEXT_REASON


def test_explicit_domain_cannot_echo_full_document_subject_via_section():
    source = section("## 章节甲")
    assert extract(source, business_domain="章节甲").core_definitions
    source["readonly_context"]["document_context"] = dict(
        kind="title", line=1, subject="章节甲", attribution_only=True
    )
    assert not normalized_claim(source, business_domain="章节甲")["core_definitions"]
    source["readonly_context"] = {"heading_path": [[1, "Alpha:"], [2, "## Alpha"]]}
    assert not normalized_claim(source, business_domain="Alpha")["core_definitions"]


def test_section_only_mention_cannot_fill_domain_even_when_scope_is_missing():
    source = section("## 章节甲")
    source["mentions"][0]["business_domain"] = "章节甲"
    index = wire.Stage2EvidenceIndex([source])
    assert "business_domain" not in index.source_payload(source)["mentions"][0]
    assert not extract(source, business_domain="未说明").core_definitions


def test_conflicting_linked_domains_are_not_resolved_by_discarding_a_section():
    source = section("# 主题甲", "## 章节甲")
    source["mentions"] = [
        dict(mention_id="m1", business_domain="主题甲"),
        dict(mention_id="m2", business_domain="章节甲"),
    ]
    claim = dict(
        source_id=source["id"],
        lines=35,
        mention_ids=["u1", "u2"],
        rule=dict(
            target="指标甲",
            object="指标甲",
            statement_type="definition",
            assertion="原文甲",
            business_domain="未说明",
            applicable_scope="未说明",
        ),
    )
    batch = materialize_stage2_extract_v3("指标甲", [source], dict(claims=[claim]))
    assert batch.source_coverage[0].pending_reason == wire.UNRESOLVED_CONTEXT_REASON


def test_recovery_does_not_create_a_valid_physical_binding_index():
    source = heading("# 指标甲")
    raw = dict(
        claims=[],
        pending=[dict(source_id=source["id"], reason="仅有标题")],
        physical_evidence=[dict(claim_index=0, evidence=dict(lines=[7, 7]))],
    )
    with pytest.raises(ValueError, match="INVALID_CLAIM_INDEX"):
        materialize_stage2_extract_v3("指标甲", [source], raw)


def test_absent_scope_recovers_without_changing_sibling_coverage():
    source = section("## 章节甲")
    title = heading("# 指标甲", None, target=None, first=1)
    rule = dict(
        target="指标甲",
        object="指标甲",
        statement_type="definition",
        assertion="原文甲",
        business_domain="主题甲",
    )
    claim = dict(source_id=source["id"], lines=35, rule=rule)
    row = dict(source_id=title["id"], reason="仅有标题")
    batch = materialize_stage2_extract_v3(
        "指标甲", [title, source], dict(claims=[claim], pending=[row])
    )
    by_source = batch.grouped()
    assert by_source[source["id"]][0].rule.applicable_scope == "章节甲"
    assert by_source[title["id"]][0].rule.assertion == "指标甲"
    assert all(len(row.rule_ids) == 1 and not row.pending_reason for row in batch.source_coverage)


def test_pending_validation_still_rejects_duplicates_and_conflicting_targets():
    source = heading("# 指标甲")
    row = dict(source_id=source["id"], reason="仅有标题")
    with pytest.raises(ValueError, match="INVALID_PENDING"):
        materialize_stage2_extract_v3("指标甲", [source], dict(claims=[], pending=[row, row]))
    source["target"] = "指标乙"
    assert not pending(source, target="指标乙").core_definitions


@pytest.mark.parametrize("scope", ["未说明", "不适用", None])
def test_unique_section_supplies_only_scope(scope):
    source = section("# 主题甲", "## 章节甲")
    batch = extract(source, applicable_scope=scope)
    assert batch.core_definitions
    rule = batch.core_definitions[0].rule
    assert (rule.business_domain, rule.applicable_scope) == ("主题甲", "章节甲")
    assert not extract(source, business_domain="未说明").core_definitions
    assert (
        extract(source, applicable_scope="范围乙").core_definitions[0].rule.applicable_scope
        == "范围乙"
    )


@pytest.mark.parametrize(
    "titles",
    [
        ("# 主题甲",),
        ("## 章节甲", "### 章节乙"),
        ("## 章节甲", "### 章节甲"),
        ("## 排除章节甲",),
        ("## 章节甲除外",),
        ("## Not Alpha",),
        ("## 章节甲（不适用）",),
        ("## FOO-BAR-001",),
        ("## col_a",),
        ("## 表：db_a.tbl_a",),
        ("## 章节甲", "### col_a"),
        ("# 排除章节甲", "## 章节甲"),
        ("## 章节甲", "### 未说明"),
    ],
)
def test_unsafe_or_ambiguous_path_cannot_fill_scope(titles):
    batch = extract(section(*titles))
    assert not batch.core_definitions
    assert batch.source_coverage[0].pending_reason == wire.UNRESOLVED_CONTEXT_REASON


@pytest.mark.parametrize(
    "title,value",
    [
        ("# 表：db_a.tbl_a", "db_a.tbl_a"),
        ("## col_a", "col_a"),
        ("# FOO-BAR-001", "FOO-BAR-001"),
        ("## 排除章节甲", "章节甲"),
    ],
)
@pytest.mark.parametrize("field", ["business_domain", "applicable_scope"])
def test_unsafe_heading_cannot_supply_mention_or_explicit_echo(title, value, field):
    source = section(title)
    source["mentions"][0][field] = value
    index = wire.Stage2EvidenceIndex([source])
    assert not index.grounds_context(source["id"], value)
    assert field not in index.source_payload(source)["mentions"][0]
    fields = dict(business_domain="主题甲", applicable_scope="范围甲")
    fields[field] = value
    assert not extract(source, **fields).core_definitions


@pytest.mark.parametrize("term", ["项甲乘项乙", "项甲满100次"])
def test_compact_formula_and_threshold_titles_never_recover(term):
    assert not pending(heading(f"# {term}", term, target=term), target=term).core_definitions
    assert not extract(section(f"## {term}")).core_definitions


@pytest.mark.parametrize("label", ["非本地项类", "不含甲项值", "不可变项类"])
def test_explicit_scope_keeps_lexical_compound_headings(label):
    batch = extract(section(f"## {label}"), applicable_scope=label)
    assert batch.core_definitions[0].rule.applicable_scope == label


def test_explicit_domain_under_overlapping_doc_title_preserves_lexical_section():
    source = frozen_source("范围乙 原文甲", first=35)
    source["readonly_context"] = {
        "heading_path": [[30, "# 非标类别说明"], [31, "## 非标类别"]],
        "document_context": {"kind": "title", "subject": "非标类别说明"},
    }
    batch = extract(source, business_domain="非标类别", applicable_scope="范围乙")
    assert [
        (c.rule.business_domain, c.rule.applicable_scope) for c in batch.core_definitions
    ] == [("非标类别", "范围乙")]


@pytest.mark.parametrize("ancestor", ["# 未纳入范围", "# 不统计以下内容"])
def test_exclusion_ancestors_block_inherited_scope_recovery(ancestor):
    source = section(ancestor, "## 章节甲")
    assert not extract(source).core_definitions
    source["mentions"][0]["applicable_scope"] = "章节甲"
    assert not extract(source).core_definitions


def test_production_source_without_target_key_recovers_only_on_exact_match():
    exact = heading("# 口径变体：指标甲", "指标甲", target=None)
    assert "target" not in exact
    assert len(pending(exact, target="指标甲").core_definitions) == 1
    mismatched = heading("# XQZ", "XQZ", target=None)
    batch = pending(mismatched, target="xqz")
    assert not batch.core_definitions
    assert batch.source_coverage[0].pending_reason == "仅有标题"
