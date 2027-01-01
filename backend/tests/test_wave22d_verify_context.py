import json

import pytest
from test_document_snapshots import kb as kb
from test_semantic_wire_v3 import frozen_source
from test_wave20f_repair_retry import Repair, analyze, payload, prepare
from test_wave_g_structural_index import parse

from semantica_agent.modules.distillation import semantic_verify as verify
from semantica_agent.modules.distillation import semantic_wire as wire
from semantica_agent.modules.documents.structural_index import build_structural_index
from semantica_agent.semantic_audit.wire import EvidencePointer


def context(text, start=3, end=3):
    doc = parse(text)
    structure = build_structural_index(doc.lines, doc.sections, doc.file_format)
    return structure.readonly_context(doc.lines, start, end)


@pytest.mark.parametrize(
    ("identity", "heading", "kind", "number"),
    [
        ('title: "Alpha" # hidden', "# Alpha", "title", 2),
        ("name: Alpha", "", "name", 2),
        ("# hidden", "# Alpha", "h1", 5),
    ],
)
def test_subject_is_attribution_only(identity, heading, kind, number):
    text = f"---\n{identity}\nx: y\n---\n{heading}\n## hidden\nz: hidden"
    source = frozen_source("x: y", first=3)
    source["readonly_context"] = context(text)
    index = wire.Stage2EvidenceIndex([source])
    audit = wire.candidate_payload(index, [source], {}, [], None)[0][0]
    for row in (verify._wire([source])[0], verify._wire([source], blind=True)[0], audit):
        subject = row["document_context"]
        assert (subject["subject"], subject["kind"], subject["line"]) == ("Alpha", kind, number)
        assert subject["attribution_only"]
        assert "hidden" not in json.dumps(row)
        assert row["rows"] == [[3, "x: y"]]
    assert not index.grounds_context(source["id"], "Alpha")
    with pytest.raises(ValueError, match="INVALID_RANGE"):
        index.resolve(source["id"], EvidencePointer(lines=[number, number]))
    assert not context(text, 3, 5)
    assert "document_context" not in context(text, 7, 7)


@pytest.mark.parametrize(
    ("identity", "suffix"),
    [
        ("title: Alpha", "# Beta"),
        ("title: Alpha", "# Alpha\n# Beta"),
        ("title: Alpha\nname: Beta", ""),
        ("title: Alpha\ntitle: Alpha", ""),
        ("x:\n  title: Alpha", ""),
        ("title: [Alpha]", "# Alpha"),
        ("title: [", "# Alpha"),
        ("title: " + "a" * 513, ""),
        ("# Alpha", "```\n# Beta\n```"),
        ("a: b", "## A\n# Beta"),
    ],
)
def test_ambiguous_or_unbounded_subject_is_withheld(identity, suffix):
    assert not context(f"---\n{identity}\nx: y\n---\n{suffix}")


def test_subject_never_repeats_owned_line():
    assert not context("---\ntitle: Alpha\nx: y\n---", 2, 3)
    assert not context("prefix\n---\nx: y\n---\n# Alpha")


@pytest.mark.parametrize("reason", ["invalid_mention_link", "empty_mention_list"])
def test_singleton_correction_and_rejection(monkeypatch, reason):
    source = frozen_source("Alpha")
    key = source["id"]
    monkeypatch.setattr(verify, "request", lambda model, prompt, data, schema: data)
    retry = verify._extract_retry("Alpha", [source], None, None, reason)
    correction = retry["correction"]
    assert correction["allowed_mention_aliases"] == {key: ["u1"]}
    assert correction["mention_constraints"] == dict(
        wire.MENTION_CONSTRAINTS, singleton_valid_example=["u1"]
    )
    assert correction["singleton_example"] == dict(source_id=key, mention_ids=["u1"])
    assert "persistent" not in json.dumps(retry)
    rule = dict(
        target="Alpha", object="Alpha", business_domain="Beta", applicable_scope="Gamma",
        assertion="Alpha", statement_type="definition",
    )
    answer = dict(claims=[dict(source_id=key, lines=7, rule=rule, mention_ids=[])])
    with pytest.raises(wire.MentionValidationError) as error:
        verify.materialize_stage2_extract_v3("Alpha", [source], answer, validate_public=False)
    assert error.value.subtype == "empty_mention_list"


class RetryGateway(Repair):
    def __init__(self):
        super().__init__()
        self.retries = {}
        self.omitted = False

    def complete(self, *, request, model, **kwargs):
        data = payload(request)
        correction = data.get("correction")
        if correction:
            self.retries[correction["failure_code"]] = data
        if "InventoryWireV3" in json.loads(request)["messages"][0]["content"]:
            if model == "second" and not self.omitted:
                self.omitted = True
                assert len(data["sources"]) == 2
                return dict(inventories=[dict(source_id=data["sources"][0]["id"], obligations=[])])
            return dict(inventories=[
                dict(source_id=s["id"], obligations=[
                    dict(kind="EXCEPTION", polarity="EXCLUDED", evidence=dict(lines=[2, 2])),
                    dict(kind="FACT", polarity="REQUIRED", evidence=dict(lines=[2, 2])),
                ]) for s in data["sources"]
            ])
        answer = super().complete(request=request, model=model, **kwargs)
        for row in answer.get("verdicts", []):
            if row["verdict"] == "FAIL_REPAIRABLE":
                row["dispositions"][0].update(disposition="MISSING", claim_ids=[])
        return answer

    def result(self, stage, answer):
        if stage == "extract" and len(self.sizes(stage)) == 1:
            answer["pending"] = [dict(source_id=answer["claims"][0]["source_id"], reason="x")]
        return answer


def test_retry_isolation_and_source_local_repair_associations(kb):
    gateway = RetryGateway()
    assert analyze(prepare(kb, 2), gateway).phase == "merged"
    pending = gateway.retries["invalid_pending"]
    ids = [s["id"] for s in pending["sources"]]
    assert pending["correction"]["allowed_source_ids"] == ids
    assert pending["correction"]["coverage_constraints"]["claims_xor_pending"]
    blind = gateway.retries["coverage_incomplete"]
    assert set(blind) == {"sources", "target", "correction"}
    assert blind["correction"]["expected_source_ids"] == [s["id"] for s in blind["sources"]]
    assert blind["correction"]["coverage_constraints"]["exactly_once_per_source"]
    for source in blind["sources"]:
        assert not {"claims", "mentions", "pending", "own_inventory", "defects"} & source.keys()
    repair = payload(gateway.packets[0])
    assert "reference" in repair["repair_constraints"]["separate_claims"]
    assert "COVERED" in repair["repair_constraints"]["preserve"]
    for row in repair["sources"]:
        failed, covered = row["obligations"]
        assert failed["assessments"] == [
            dict(role="verifier_1", disposition="MISSING", claim_ids=[]),
            dict(role="verifier_2", disposition="COVERED", claim_ids=["r1"]),
        ]
        assert [a["claim_ids"] for a in covered["assessments"]] == [["r1"], ["r1"]]
        assert all(a["disposition"] == "COVERED" for a in covered["assessments"])
        assert any(d.get("obligation_id") == failed["id"] for d in repair["defects"][row["id"]])


@pytest.mark.parametrize(
    ("identity", "suffix"),
    [
        ("title: Alpha", "<!-- note -->\n# Beta"),
        ('title: "<!--"', "# Beta"),
        ('title: "```"', "# Beta"),
        ('title: "\\U00110000"', "# Alpha"),
        ('title: "db.raw.events"', "# db.raw.events"),
        ('title: "raw_events_d"', ""),
    ],
)
def test_frontmatter_conflict_malformed_and_physical_subject_withheld(identity, suffix):
    assert not context(f"---\n{identity}\nx: y\n---\n{suffix}")


def test_blind_projection_strips_nested_and_physical_context():
    source = frozen_source("x: y", first=3)
    source["readonly_context"] = {
        "document_context": {
            "kind": "title",
            "line": 2,
            "subject": "Alpha",
            "attribution_only": True,
            "claims": [{"id": "leak"}],
            "rule": {"target": "leak"},
            "target_hint": "leak",
        },
        "heading_path": [[1, "# Alpha"]],
        "claims": [{"id": "outer_leak"}],
        "target_hint": "outer_leak",
    }
    blind_row = verify._wire([source], blind=True)[0]
    assert set(blind_row["document_context"]) == {
        "kind",
        "line",
        "subject",
        "attribution_only",
        "usage",
    }
    assert set(blind_row["readonly_context"]) == {"heading_path"}
    assert "leak" not in json.dumps(blind_row)

    phys_source = frozen_source("x: y", first=3)
    phys_source["readonly_context"] = {
        "document_context": {
            "kind": "title",
            "line": 2,
            "subject": "db.raw.events",
            "attribution_only": True,
        }
    }
    assert "document_context" not in verify._wire([phys_source], blind=True)[0]
    # Even when document_context was stripped by the loader, ungrounded physical tokens
    # cannot enter public fields, and per-source leak isolation preserves valid siblings.
    plain_source = frozen_source("x: y", first=3)
    for bad_val in ("db.raw.events", "raw_events_d", "`events`", "WHERE active = 1"):
        for field in ("business_domain", "assertion"):
            rule = dict(
                target="Alpha",
                object="Alpha",
                business_domain=bad_val if field == "business_domain" else "Beta",
                applicable_scope="Gamma",
                assertion=bad_val if field == "assertion" else "x: y",
                statement_type="definition",
            )
            answer = dict(
                claims=[
                    dict(source_id=plain_source["id"], lines=3, rule=rule, mention_ids=["u1"])
                ]
            )
            with pytest.raises(ValueError, match="PHYSICAL_LEAK"):
                verify.materialize_stage2_extract_v3(
                    "Alpha", [plain_source], answer, validate_public=True
                )

    bad_source = frozen_source("x: y", first=3)
    bad_source["readonly_context"] = {
        "document_context": {
            "kind": "title",
            "line": 2,
            "subject": "SecretSubject",
            "attribution_only": True,
        }
    }
    good_source = frozen_source("z: w", first=4)
    good_rule = dict(
        target="Alpha",
        object="Alpha",
        business_domain="Beta",
        applicable_scope="Gamma",
        assertion="z: w",
        statement_type="definition",
    )
    bad_rule = dict(
        target="Alpha",
        object="SecretSubject",
        business_domain="Beta",
        applicable_scope="Gamma",
        assertion="x: y",
        statement_type="definition",
    )
    two_source = verify.materialize_stage2_extract_v3(
        "Alpha",
        [bad_source, good_source],
        dict(
            claims=[
                dict(source_id=bad_source["id"], lines=3, rule=bad_rule, mention_ids=["u1"]),
                dict(source_id=good_source["id"], lines=4, rule=good_rule, mention_ids=["u1"]),
            ]
        ),
        validate_public=False,
    )
    leaked = verify._public_leaks_by_source(
        two_source,
        set(),
        {bad_source["id"]: bad_source, good_source["id"]: good_source},
        target="Alpha",
    )
    assert leaked == {bad_source["id"]}
    assert good_source["id"] not in leaked

