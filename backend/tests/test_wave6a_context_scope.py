from hashlib import sha256
from types import SimpleNamespace

import pytest
from test_semantic_wire_v3 import frozen_source

from semantica_agent.modules.distillation import semantic_verify as verify
from semantica_agent.modules.distillation import semantic_wire as wire
from semantica_agent.semantic_audit.contracts import SourceAuditVerdict


def source_with_context(*headings, text="X includes Y"):
    source = frozen_source(text)
    source["readonly_context"] = {
        "heading_path": [[i, heading] for i, heading in enumerate(headings, 1)]
    }
    source["mentions"][0].update(business_domain="Alpha", applicable_scope="Beta")
    return source


def extract(source, aliases=("u1",), domain="未说明"):
    rule = dict(
        target="X",
        object="X",
        statement_type="definition",
        assertion=source["text"],
        business_domain=domain,
        applicable_scope="不适用",
    )
    claim = dict(source_id=source["id"], lines=[7, 7], mention_ids=list(aliases), rule=rule)
    return verify.materialize_stage2_extract_v3("X", [source], dict(claims=[claim]))


def assert_pending(batch):
    assert not batch.core_definitions
    assert batch.source_coverage[0].pending_reason == wire.UNRESOLVED_CONTEXT_REASON


def test_inherited_headings_recover_only_linked_context_and_preserve_explicit_values():
    source = source_with_context("# ALPHA", "## Beta", "### Gamma")
    batch = extract(source)
    assert batch.core_definitions
    rule = batch.core_definitions[0].rule
    assert (rule.business_domain, rule.applicable_scope) == ("Alpha", "Beta")
    source["mentions"].append(dict(mention_id="other", business_domain="Gamma"))
    assert_pending(extract(source, ("u1", "u2")))
    explicit = extract(source, ("u1", "u2"), domain="Gamma").core_definitions[0].rule
    assert (explicit.business_domain, explicit.applicable_scope) == ("Gamma", "Beta")


@pytest.mark.parametrize(
    ("text", "headings", "retained"),
    [
        ("X includes Y", ("# Alpha", "## Not Alpha", "### Beta"), {"applicable_scope": "Beta"}),
        ("Alpha X includes Y", ("# Alpha (excluded)", "## Beta"), {"applicable_scope": "Beta"}),
        ("Not Alpha", ("# Alpha", "## Beta"), {"applicable_scope": "Beta"}),
        ("X includes Y", ("# Alpha", "## Beta excluded"), {"business_domain": "Alpha"}),
    ],
)
def test_exclusion_blocks_both_projection_and_recovery(text, headings, retained):
    source = source_with_context(*headings, text=text)
    assert_pending(extract(source))
    mention = wire.Stage2EvidenceIndex([source]).source_payload(source)["mentions"][0]
    assert mention == {"mention_id": "u1", **retained}


@pytest.mark.parametrize("affirmative", [(), ("# Alpha",)])
@pytest.mark.parametrize(
    "heading",
    [
        "## Excluding Alpha",
        "# Alpha is not included",
        "# Alpha (unsupported)",
        "# Alpha are not included",
        "# Alpha (not included)",
        "# Alpha (out of scope)",
        "# Alpha (omitted)",
        "# Alpha deprecated",
        "# Alpha 不支持",
        "# Alpha（不包含）",
    ],
)
def test_negative_heading_vetoes_context(heading, affirmative):
    source = source_with_context(*affirmative, heading, "### Beta")
    index = wire.Stage2EvidenceIndex([source])
    assert "business_domain" not in index.source_payload(source)["mentions"][0]
    assert_pending(extract(source))


@pytest.mark.parametrize("context", [None, {"heading_path": None}])
def test_null_heading_context_uses_source_only(context):
    source = source_with_context(text="Alpha Beta X includes Y")
    source["readonly_context"] = context
    assert extract(source).core_definitions


@pytest.mark.parametrize(
    ("heading", "supported"),
    [
        ("# [Gamma](./Alpha.md)", False),
        ("# [Gamma](./folder(a(b)c)/Alpha.md)", False),
        ("# [Alpha](./gamma.md)", True),
        ("# [Alpha](./excluded(a)/topic.md)", True),
    ],
)
def test_only_visible_link_label_can_ground_context(heading, supported):
    source = source_with_context(heading, "## Beta")
    index = wire.Stage2EvidenceIndex([source])
    payload = index.source_payload(source)
    assert payload["readonly_context"]["heading_path"][0][1] == heading
    assert index.context_fragments[source["id"]][1] == heading
    assert ("business_domain" in payload["mentions"][0]) == supported
    if supported:
        assert extract(source).core_definitions[0].rule.business_domain == "Alpha"
    else:
        assert_pending(extract(source))


def test_source_and_heading_support_can_coexist_with_unrelated_exclusions():
    source = source_with_context("# Alpha", "## Not Betamax", text="Beta includes X")
    source["readonly_context"]["table_header"] = [[5, "| Not Alpha |"]]
    rule = extract(source).core_definitions[0].rule
    assert (rule.business_domain, rule.applicable_scope) == ("Alpha", "Beta")


def test_headings_cannot_be_joined_or_supplemented_by_table_headers():
    source = source_with_context("Alpha", "Beta")
    source["mentions"][0]["business_domain"] = "Alpha Beta"
    source["readonly_context"]["table_header"] = [[5, "| Alpha Beta | Beta |"]]
    for headings in (source["readonly_context"]["heading_path"], []):
        source["readonly_context"]["heading_path"] = headings
        assert_pending(extract(source))
        mention = wire.Stage2EvidenceIndex([source]).source_payload(source)["mentions"][0]
        assert "business_domain" not in mention
        assert ("applicable_scope" in mention) == bool(headings)


def test_projection_filters_fields_independently_without_mutating_replay_context():
    source = source_with_context("# Alpha", text="X includes Gamma")
    source["mentions"].append(
        dict(mention_id="other", business_domain="Delta", applicable_scope="Gamma")
    )
    index = wire.Stage2EvidenceIndex([source])
    assert index.source_payload(source)["mentions"] == [
        dict(mention_id="u1", business_domain="Alpha"),
        dict(mention_id="u2", applicable_scope="Gamma"),
    ]
    assert "mentions" not in index.source_payload(source, blind=True)
    assert index.mentions[source["id"]] == {"u1": "persistent", "u2": "other"}
    assert index.mention_context[source["id"], "persistent"]["applicable_scope"] == "Beta"
    assert index.mention_context[source["id"], "other"]["business_domain"] == "Delta"
    assert source["mentions"][0]["applicable_scope"] == "Beta"


@pytest.mark.parametrize(
    "prompt",
    verify.PROMPTS[:4],
    ids=["derive", "list", "assess", "correct"],
)
def test_target_scope(prompt):
    text = " ".join(prompt.split())
    assert "supplied frozen target" in text
    assert "defines, calculates, constrains, qualifies, excludes, relates to" in text
    assert "shared obligations" in text and "relationships to other entities" in text
    assert "unrelated peers" in text and "no effect on the target" in text
    assert "preserve the obligation and report the uncertainty" in text


def test_heading_semantics_and_public_assertions():
    for block in (verify._TARGET_SCOPE, verify._HEADING_CONTEXT, verify._PUBLIC_ASSERTION):
        assert [prompt.count(block) for prompt in verify.PROMPTS] == [1, 1, 1, 1, 0]
    for prompt in verify.PROMPTS[:4]:
        text = " ".join(prompt.split())
        assert "top-level heading" in text and "inherited section heading" in text
        assert "readonly_context.heading_path" in text and "explicit domain label" in text
        assert "ungrounded Stage 1" in text
    for prompt in verify.PROMPTS[:4]:
        text = " ".join(prompt.split())
        assert "relative Markdown link" in text and "visible label" in text
        assert "internal Zone A links" in text
        assert "named peer concept, metric, or component" in text
        assert "opaque undefined acronyms" in text and "unresolved_subterms" in text


def test_inventory_and_auditor_link_and_peer_guidance():
    inventory = " ".join(verify.PROMPTS[1].split())
    assert "set value_or_operator to the exact visible label text" in inventory
    assert "never the relative file path or destination" in inventory
    audit = " ".join(verify.PROMPTS[2].split())
    assert "Accept omission of internal relative Markdown file paths" in audit
    assert "visible label and reference meaning are preserved" in audit
    assert "Accept clearly named peer concepts in self-contained definitions" in audit
    assert "without requiring unresolved_subterms" in audit


def audit_with_two_passes(monkeypatch, text, rules, obligations=(), second=None):
    source = frozen_source(text)
    key = source["id"]
    index = wire.Stage2EvidenceIndex([source])
    claims = []
    for fields in rules:
        rule = dict(target="X", statement_type="definition")
        if fields.get("statement_type") != "reference":
            rule.update(object="X", business_domain="Alpha", applicable_scope="Beta")
        rule.update(fields)
        claims.append(dict(source_id=key, lines=[7, 7], mention_ids=["u1"], rule=rule))
    batch = verify.materialize_stage2_extract_v3("X", [source], dict(claims=claims))
    ids = [claim.id for claim in batch.grouped()[key]]
    assert len(ids) == len(rules)
    inventories, votes = {}, {}
    for role, items in (
        ("verifier_1", obligations),
        ("verifier_2", obligations if second is None else second),
    ):
        if items is None:
            inventories[role] = []
            votes[role] = [SourceAuditVerdict(source_id=key, verdict="PASS")]
            continue
        rows = [{"polarity": "REQUIRED", "evidence": {"lines": [7, 7]}, **item} for item in items]
        inv = verify.materialize_inventory_v3(
            verify.InventoryWireV3(inventories=[dict(source_id=key, obligations=rows)]),
            role=role,
            sources=index,
            expected_source_ids=(key,),
        ).inventories
        inventories[role] = inv
        votes[role] = [
            SourceAuditVerdict(
                source_id=key,
                verdict="PASS",
                dispositions=[
                    dict(obligation_id=o.id, disposition="COVERED", claim_ids=ids)
                    for o in inv[0].obligations
                ],
            )
        ]
    policy = SimpleNamespace(verifiers=[SimpleNamespace(role=r) for r in votes])
    journal = SimpleNamespace(calls=SimpleNamespace(policy=policy))
    monkeypatch.setattr(verify, "_parallel", lambda *args, **kwargs: votes)
    decision = verify._audit(journal, [source], batch, inventories, 0, index)
    return key in decision.accepted_source_ids, {d.code for d in decision.defects_by_source[key]}


def test_reference_literal_omits_numeric_destination(monkeypatch):
    assert audit_with_two_passes(
        monkeypatch,
        "See [Visible Label](./2025/topic.md)",
        [dict(statement_type="reference", assertion="See Visible Label")],
        [dict(kind="REFERENCE", value_or_operator="Visible Label")],
    ) == (True, set())


@pytest.mark.parametrize("structured", [True, False])
def test_sibling_exception_must_be_structured(monkeypatch, structured):
    accepted, codes = audit_with_two_passes(
        monkeypatch,
        "X includes Y. 排除测试单",
        [
            dict(assertion="X includes Y"),
            dict(assertion="排除测试单", exceptions=["排除测试单"] if structured else []),
        ],
        [dict(kind="EXCEPTION", polarity="EXCLUDED", value_or_operator="测试单")],
    )
    assert accepted == structured
    assert ("EXCEPTION_OMISSION" in codes) != structured


@pytest.mark.parametrize(
    ("prefix", "second", "drift"),
    [
        ("X includes Y. Z applies from", [], False),
        ("X includes Y. Z applies from", [dict(kind="DEFINITION", value_or_operator="Y")], False),
        ("X includes Y.\nZ applies from", [dict(kind="DEFINITION", value_or_operator="Y")], False),
        ("X includes Y from", [], True),
        ("X includes Y. X applies from", [], True),
        ("X includes Y. Both apply from", [], True),
        ("X includes Y. Effective from", [], True),
        ("X includes Y. It applies from", [], True),
        ("X includes Y until 2025-01-01. Z applies from", [], True),
        ("X includes Y. Z constrains X. Z applies from", [], True),
        ("X includes Y. Y applies from", [], True),
        ("X includes Y. Z applies from", [dict(kind="PERIOD", applies_to="X")], True),
        (
            "X includes Y. Z applies from",
            [dict(kind="DEFINITION", value_or_operator="2025-01-01")],
            True,
        ),
    ],
)
def test_only_unrelated_peer_period_can_be_omitted(monkeypatch, prefix, second, drift):
    accepted, codes = audit_with_two_passes(
        monkeypatch,
        f"{prefix} 2025-01-01 to 2025-12-31.",
        [dict(assertion="X includes Y")],
        obligations=second if second and all(o.get("kind") == "DEFINITION" for o in second) else (),
        second=second,
    )
    assert ("TEMPORAL_DRIFT" in codes) == drift
    assert accepted != drift


@pytest.mark.parametrize(
    "fields",
    [
        dict(effective_from="2025-01-01"),
        dict(effective_to="2025-12-31"),
        dict(effective_from="2024-06-15"),
        dict(effective_from="2024-06-15", effective_to="2024-09-30"),
        dict(assertion="X includes Y from 2025-01-01"),
    ],
)
def test_claim_bound_keeps_temporal_drift(monkeypatch, fields):
    accepted, codes = audit_with_two_passes(
        monkeypatch,
        "X includes Y. Z applies from 2025-01-01 to 2025-12-31.",
        [{"assertion": "X includes Y", **fields}],
        obligations=[dict(kind="DEFINITION", value_or_operator="Y")],
        second=[dict(kind="DEFINITION", value_or_operator="Y")],
    )
    assert not accepted and "TEMPORAL_DRIFT" in codes


def test_missing_inventory_keeps_temporal_drift(monkeypatch):
    accepted, codes = audit_with_two_passes(
        monkeypatch,
        "X includes Y. Z applies from 2025-01-01 to 2025-12-31.",
        [dict(assertion="X includes Y")],
        obligations=None,
        second=[],
    )
    assert not accepted and "TEMPORAL_DRIFT" in codes


def test_joint_coverage_requires_relevant_structured_support():
    text = " ".join(verify.PROMPTS[2].split())
    assert "jointly" in text and "every necessary supporting claim_id" in text
    assert "EXCEPTION_OMISSION or CONDITION_OMISSION" in text
    assert "sibling claim" in text and "structured conditions or exceptions" in text
    assert "prose alone" in text and "unrelated claim or scope" in text


def test_frozen_contract_and_generic_prompt_language():
    assert verify.STAGE2_BEHAVIOR_REVISION == "stage2-ossie-v1"
    assert verify.PROTOCOL_V3 == "verify-v3"
    assert verify.RULES_V3 == "semantic-v15"
    assert sha256(verify.PROMPTS[4].encode()).hexdigest() == (
        "634243c2bf51aba03d7297b1d6b914a5dfbc41a19487428e88ad791723e46f91"
    )
    for prompt in verify.PROMPTS[:4]:
        assert prompt.isascii()
        assert all(label not in prompt for label in ("Alpha", "Beta", "Gamma", "Delta"))
