import json

import pytest
from test_stage1_adaptive_execution import receipts
from test_stage1_obligation_repair import resume, stop_after_retry, warehouse_project
from test_stage1_semantic_v2 import env as env
from test_stage1_semantic_v2 import run, second
from test_stage1_wave_b import span

from semantica_agent.modules.documents import semantic_migration as migration
from semantica_agent.modules.documents.semantic_extraction import disclosed
from semantica_agent.semantic_audit.diagnostics import classify_validation_error


@pytest.mark.parametrize(
    "owner, restart, echo",
    [("s2", False, False), ("sec_2", True, False), ("foreign", True, True)],
)
def test_unknown_source_restrictions_survive_clean_retry(env, monkeypatch, owner, restart, echo):
    warehouse_project(env)
    client, settings, gateway = env
    second(client)
    settings.zone_a_partial_quarantine_enabled = True
    original = gateway.call_semantic_stage
    attempts = 0
    fields = (
        dict(proposed_table_ref="absent_table", proposed_column="absent_column")
        if echo
        else dict(proposed_column="local_col")
    )

    def respond(**kwargs):
        nonlocal attempts
        answer = original(**kwargs)
        if kwargs["stage"] == "extract":
            attempts += 1
            if attempts == 1:
                answer["sources"][1].update(
                    source_id=owner,
                    candidates=[dict(term="item", summary="item", lines=2, **fields)],
                )
            elif echo:
                answer["sources"][0]["claims"][0]["term"] = "absent_column"
        return answer

    monkeypatch.setattr(gateway, "call_semantic_stage", respond)
    text = "# A\n# `ns.tbl.local_col`\n# C\n# D\n# E\n# F\n# G"
    with monkeypatch.context() as patch:
        if restart:
            stop_after_retry(patch)
        task, audit = run(env, text)
    marker = next(r for r in receipts(env) if r["kind"] == "validation_retry")
    assert marker["reason"] == "MODEL_RESPONSE_INVALID"
    assert marker["diagnostic"]["reason"] == "unknown_source"
    expected = [f"p1_s{i}" for i in range(1, 8)]
    assert marker["_blocked_sources"] == expected
    for value in fields.values():
        assert value not in json.dumps(marker)
        assert disclosed(value, (), tokens=marker["_redaction_tokens"])
    if restart:
        assert attempts == 1 and audit is None
        task, audit = resume(env, task)
    assert attempts == 2 and task["stage"] == "verify_warning"
    assert not task["partial_quarantine"] and task["candidate_manifest_sha256"] is None
    assert sorted(
        d["source_id"]
        for d in audit["verification_diffs"]
        if d["code"] == "FABRICATED_MAPPING_BLOCKED"
    ) == expected
    if echo:
        assert audit["semantic_audit"]["quarantine_denial_reason"] == "invalidated_sources"
        for value in fields.values():
            assert value not in json.dumps([task, audit, receipts(env)])


SPANS = (
    span("p1_s1", "`ns.tbl.local_col`\n[Next](./next.md)"),
    span("p1_s2", "`other_col`", 3),
)


def source(**fields):
    candidate = dict(term="item", summary="item", lines=1)
    candidate.update(fields)
    return dict(source_id="p1_s1", unresolved_reason="check", candidates=[candidate])


@pytest.mark.parametrize(
    "fields",
    [
        dict(proposed_column="invented"),
        dict(proposed_table_ref="ns.tbl", proposed_column="absent"),
        dict(proposed_table_ref="ns.tbl", proposed_column="other_col"),
        dict(lines=2, proposed_table_ref="ns.tbl", proposed_column="local_col"),
    ],
)
def test_unsupported_mapping_strips_group_only_for_owner(fields):
    blocked, private = set(), set()
    cleaned = migration._clean_warehouse_reply(
        dict(sources=[source(**fields)]),
        private,
        [],
        patch=False,
        spans=SPANS,
        blocked_sources=blocked,
    )
    assert blocked == {"p1_s1"}
    assert fields["proposed_column"] in private
    assert cleaned["_blocked_mappings"][0][:2] == ["p1_s1", 0]
    assert not set(migration.MAPPING_FIELDS).intersection(cleaned["sources"][0]["candidates"][0])


@pytest.mark.parametrize(
    "row",
    [
        source(proposed_table_ref="ns.tbl", proposed_column="local_col"),
        source(proposed_column=None),
        dict(
            source_id="p1_s1",
            claims=[dict(term="Next", lines=2, type="reference", claim="[Next](./next.md)")],
        ),
    ],
)
def test_grounded_or_absent_mapping_is_unchanged(row):
    blocked, private, tokens = set(), set(), []
    reply = dict(sources=[row])
    cleaned = migration._clean_warehouse_reply(
        reply, private, tokens, patch=False, spans=SPANS, blocked_sources=blocked
    )
    assert cleaned == reply
    assert not blocked and not private and not tokens


@pytest.mark.parametrize("strict", [True, False])
@pytest.mark.parametrize("nested", [True, False])
def test_conflict_harvests_later_rejections_before_failing(strict, nested):
    row = source(proposed_column="local_col")
    if nested:
        row["candidates"][0]["source_id"] = "p1_s2"
    else:
        row["source_id"] = "s2"
    blocked, private = set(), set()
    with pytest.raises(ValueError, match="^UNKNOWN_SOURCE$") as error:
        migration._clean_warehouse_reply(
            dict(sources=[row, source(proposed_predicate="missing = 1")]),
            private,
            [],
            patch=False,
            spans=SPANS,
            blocked_sources=blocked,
            strict_restrictions=strict,
        )
    assert classify_validation_error(error.value) == "unknown_source"
    assert private == {"local_col", "missing = 1"}
    assert blocked == {"p1_s1", "p1_s2"}


@pytest.mark.parametrize("value, rejected", [(42, "42"), (["x"], "x"), ({"key": "y"}, "y")])
def test_invalid_mapping_value_preserves_schema_diagnostic_and_restrictions(value, rejected):
    row = source(proposed_column=value)
    row["source_id"] = "foreign"
    private, blocked = set(), set()
    with pytest.raises(ValueError) as error:
        migration._clean_warehouse_reply(
            dict(sources=[row]), private, [], patch=False, spans=SPANS, blocked_sources=blocked
        )
    reason = classify_validation_error(error.value)
    assert reason == "schema:string_type:sources.candidates.proposed_column"
    assert rejected in private and blocked == {"p1_s1", "p1_s2"}


def test_missing_owner_preserves_all_restrictions():
    row = source(proposed_column="local_col")
    del row["source_id"]
    blocked, private = set(), set()
    with pytest.raises(ValueError) as error:
        migration._clean_warehouse_reply(
            dict(sources=[row]), private, [], patch=False, spans=SPANS, blocked_sources=blocked
        )
    assert classify_validation_error(error.value).startswith("schema:missing")
    assert blocked == {"p1_s1", "p1_s2"} and private == {"local_col"}


def test_unexpected_mapping_property_is_still_forbidden():
    with pytest.raises(ValueError) as error:
        migration._clean_warehouse_reply(
            dict(sources=[source(physical_mappings=[])]),
            set(),
            [],
            patch=False,
            spans=SPANS,
            blocked_sources=set(),
        )
    assert classify_validation_error(error.value) == "schema:extra_forbidden:sources.candidates"


def test_knowledge_only_forbids_even_grounded_fields():
    private, blocked = set(), set()
    cleaned = migration._clean_knowledge_reply(
        dict(sources=[source(proposed_column="local_col", proposed_table_ref="ns.tbl")]),
        private,
        [],
        patch=False,
        spans=SPANS,
        blocked_sources=blocked,
    )
    assert blocked == {"p1_s1"} and private == {"local_col", "ns.tbl"}
    assert not set(migration.MAPPING_FIELDS).intersection(cleaned["sources"][0]["candidates"][0])


def test_knowledge_only_unknown_owner_without_private_strings_cannot_emit_receipt():
    row = source(proposed_column=None)
    row["source_id"] = "foreign"
    blocked = set()
    with pytest.raises(ValueError, match="^UNKNOWN_SOURCE$"):
        migration._clean_knowledge_reply(
            dict(sources=[row]), set(), [], patch=False, spans=SPANS, blocked_sources=blocked
        )
    assert blocked == {"p1_s1", "p1_s2"}


@pytest.mark.parametrize("bad_candidate_sid", [42, ["p1_s2"]])
def test_b1_non_string_candidate_source_id_keeps_schema_error(bad_candidate_sid):
    row = source(proposed_column="local_col")
    row["candidates"][0]["source_id"] = bad_candidate_sid
    blocked, private = set(), set()
    with pytest.raises(ValueError) as error:
        migration._clean_warehouse_reply(
            dict(sources=[row]), private, [], patch=False, spans=SPANS, blocked_sources=blocked
        )
    assert classify_validation_error(error.value) == "schema:extra_forbidden:sources.candidates"
    assert blocked == {"p1_s1", "p1_s2"} and private == {"local_col"}


def test_b1_redundant_candidate_source_id_on_other_row_keeps_schema_error():
    row_a = source(proposed_column="local_col")
    row_a["source_id"] = "foreign"
    row_b = source(proposed_column="local_col")
    row_b["candidates"][0]["source_id"] = "p1_s1"
    blocked, private = set(), set()
    with pytest.raises(ValueError) as error:
        migration._clean_warehouse_reply(
            dict(sources=[row_a, row_b]),
            private,
            [],
            patch=False,
            spans=SPANS,
            blocked_sources=blocked,
        )
    assert classify_validation_error(error.value) == "schema:extra_forbidden:sources.candidates"
    assert blocked == {"p1_s1", "p1_s2"} and private == {"local_col"}
