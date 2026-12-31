from hashlib import sha256

import pytest
from test_semantic_wire_v3 import frozen_source

from semantica_agent.modules.distillation import semantic_verify as verify
from semantica_agent.modules.distillation import semantic_wire as wire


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
    [verify._DERIVE, verify._LIST, verify._ASSESS, verify._CORRECT],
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
    for prompt in (verify._DERIVE, verify._ASSESS, verify._CORRECT):
        text = " ".join(prompt.split())
        assert "top-level heading" in text and "inherited section heading" in text
        assert "readonly_context.heading_path" in text and "explicit domain label" in text
        assert "ungrounded Stage 1" in text
    for prompt in (verify._DERIVE, verify._CORRECT):
        text = " ".join(prompt.split())
        assert "relative Markdown link" in text and "visible label" in text
        assert "internal Zone A links" in text
        assert "named peer concept, metric, or component" in text
        assert "opaque undefined acronyms" in text and "unresolved_subterms" in text


def test_joint_coverage_requires_relevant_structured_support():
    text = " ".join(verify._ASSESS.split())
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
