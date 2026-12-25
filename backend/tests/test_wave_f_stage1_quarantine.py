import hashlib
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_stage1_semantic_v2 import BUDGET, MODELS, ZONE, confirm, run, second
from test_stage1_semantic_v2 import env as env

from semantica_agent.config import Settings
from semantica_agent.core.errors import AppError
from semantica_agent.modules.documents import semantic_migration as migration
from semantica_agent.modules.documents.models import ZoneAConceptMention, ZoneAMigrationTask
from semantica_agent.modules.documents.snapshots import candidate_bytes
from semantica_agent.semantic_audit.quarantine import (
    HARD_BLOCKER_CODES,
    blocks_auto_approval,
    provenance_closed,
    spans_overlap,
    stage1_entry_quarantinable,
    stage2_reason_quarantinable,
)


def test_settings_keep_partial_quarantine_disabled_by_default():
    settings = Settings(app_env="test", auth_secret_key="x" * 32)
    assert not settings.zone_a_partial_quarantine_enabled
    assert not settings.stage2_partial_quarantine_enabled


@pytest.mark.parametrize(
    "code",
    [
        "MISSING_OBLIGATION",
        "UNSUPPORTED_CLAIM",
        "NEGATION_INVERSION",
        "CONDITION_OMISSION",
        "EXCEPTION_OMISSION",
        "TEMPORAL_DRIFT",
        "SCOPE_DRIFT",
        "FORMULA_OR_UNIT_DRIFT",
        "CLASSIFICATION_LOSS",
        "UNRESOLVED_REFERENCE",
    ],
)
def test_stage1_accepts_only_single_source_allowlisted_defects(code):
    entry = {"source_id": "source-a", "code": code}
    assert stage1_entry_quarantinable(entry)


def test_quarantine_allowlist_matches_contracts_non_leak_substantive_codes():
    from typing import get_args

    from semantica_agent.semantic_audit.contracts import SubstantiveDefectCode
    from semantica_agent.semantic_audit.quarantine import SUBSTANTIVE_DEFECT_CODES

    assert SUBSTANTIVE_DEFECT_CODES == frozenset(get_args(SubstantiveDefectCode)) - {
        "PHYSICAL_LEAK"
    }


@pytest.mark.parametrize("code", sorted(HARD_BLOCKER_CODES))
def test_stage1_rejects_hard_blockers(code):
    assert not stage1_entry_quarantinable({"source_id": "source-a", "code": code})


def test_stage1_rejects_missing_or_plural_provenance():
    assert not stage1_entry_quarantinable({"code": "MISSING_OBLIGATION"})
    assert not stage1_entry_quarantinable(
        {
            "source_id": "source-a",
            "source_ids": ["source-a", "source-b"],
            "code": "MISSING_OBLIGATION",
        }
    )
    assert not stage1_entry_quarantinable(
        {
            "source_id": "source-a",
            "code": "MISSING_OBLIGATION",
            "findings": [{"source_ids": ["source-a", "source-b"]}],
        }
    )


@pytest.mark.parametrize(
    "reason",
    [
        "核验未通过 · MISSING_OBLIGATION, UNRESOLVED_REFERENCE",
        "修复未通过 · FORMULA_OR_UNIT_DRIFT",
    ],
)
def test_stage2_accepts_prefixed_multiple_allowlisted_codes(reason):
    assert stage2_reason_quarantinable(reason)


@pytest.mark.parametrize(
    "reason",
    [
        "UNRESOLVED_REFERENCE",
        "核验未通过 · INCOMPLETE",
        "提取或独立核验不完整，请回读原文",
        "核验未通过 · UNRESOLVED_REFERENCE _REVIEW",
        "核验未通过 · PHYSICAL_LEAK",
        "核验未通过 · MISSING_OBLIGATION, _LIMIT",
        "核验未通过 · MISSING_OBLIGATION,",
        "修复未通过 · DOC_SENSITIVE_CONTENT",
        "修复未通过 · _CONFLICT",
        "修复未通过 · _BUDGET",
        "核验未通过 · ",
    ],
)
def test_stage2_rejects_bare_incomplete_and_hard_reasons(reason):
    assert not stage2_reason_quarantinable(reason)


def test_provenance_closure_blocks_substantive_quarantine_auto_approval():
    assert provenance_closed(["a"], ["b"])
    assert not provenance_closed(["a"], ["a"])
    assert blocks_auto_approval([SimpleNamespace(status="QUARANTINED")])
    assert blocks_auto_approval([{"status": "QUARANTINED"}])
    assert not blocks_auto_approval([{"status": "QUARANTINED", "substantive": False}])


def test_frozen_digest_matches_pre_wave_f():
    model = SimpleNamespace(
        role="primary", model="fixture", window=BUDGET, disable_thinking=False, wire_limit=12345
    )
    policy = SimpleNamespace(primary=model, verifiers=[], policy_digest="test", base_url="")
    args = policy, "parser", "content", "knowledge_only", []
    legacy = "55febc4673c0070020361be4922d54b3b7671190dfca7700004d7e77dae905be"
    assert migration.plan_digest_v3(*args) == legacy
    assert migration.plan_digest_v3(*args, partial_quarantine_enabled=False) == legacy
    assert migration.plan_digest_v3(*args, partial_quarantine_enabled=True) != legacy


def test_half_open_offsets():
    row = dict(start_line=1, end_line=1, start_offset=0, end_offset=3)
    assert not spans_overlap(row, dict(row, start_offset=3, end_offset=4))
    assert spans_overlap(row, dict(row, start_offset=2, end_offset=4))
    assert spans_overlap(row, dict(start_line=1, end_line=1))


def _document(env, *, enabled=True, question=False, all_bad=False):
    client, settings, gateway = env
    settings.zone_a_partial_quarantine_enabled = enabled
    second(client)
    original = gateway.call_semantic_stage

    def respond(*, stage, model, **kwargs):
        answer = original(stage=stage, model=model, **kwargs)
        if stage == "extract":
            for source in answer["sources"]:
                claim = source["claims"][0]
                source["candidates"] = [
                    dict(lines=claim["lines"], term="sales", summary=claim["claim"])
                ]
            if question:
                answer["questions"] = [
                    dict(
                        category="formula",
                        question="Which calculation applies?",
                        impact="Totals differ",
                        left_line=1,
                        right_line=2,
                    )
                ]
        if model == MODELS[2]:
            for vote in answer.get("verdicts", []):
                if all_bad or vote["source_id"] == "p1_s2":
                    vote.update(
                        verdict="FAIL_BLOCKING",
                        dispositions=[dict(obligation_id="o1", disposition="MISSING")],
                    )
        return answer

    gateway.call_semantic_stage = respond
    return run(env, "# gross\n# net")


@pytest.mark.parametrize(
    "fault", ["receipt", "role", "incomplete", "opt_in", "coverage", "coordinates", "protocol"]
)
def test_partial_snapshot_requires_frozen_complete_receipts(env, fault):
    task, audit = _document(env)
    with Session(env[0].app.state.engine) as db:
        row = db.get(ZoneAMigrationTask, task["task_id"])
        receipt = audit["semantic_audit"]
        votes = receipt["verifier_verdicts"]
        if fault == "receipt":
            del audit["semantic_audit"]
        elif fault == "role":
            del votes["verifier_2"]
        elif fault == "incomplete":
            votes["verifier_1"]["p1_s2"]["verdict"] = "INCOMPLETE"
        elif fault == "opt_in":
            anchor = json.loads(row.batches[0].anchor_json)
            del anchor["_execution"]["partial_quarantine_enabled"]
            row.batches[0].anchor_json = json.dumps(anchor)
        elif fault == "coverage":
            receipt["source_coverage"] = []
        elif fault == "protocol":
            receipt["protocol"] = "unknown"
        else:
            next(r for r in receipt["source_coverage"] if r["source_id"] == "p1_s2")["end_line"] = 1
        row.verification_payload_json = json.dumps(audit)
        with pytest.raises(AppError) as error:
            candidate_bytes(db, task["project_id"], task["task_id"])
        assert error.value.code == "A_SNAPSHOT_MISMATCH"


@pytest.mark.parametrize("sources", [None, {}, [], [{}]])
def test_corrupt_quarantine_is_not_complete(sources):
    from semantica_agent.modules.documents.usecases import _quarantine_fields

    with pytest.raises(AppError):
        _quarantine_fields(dict(partial_quarantine=True, quarantined_sources=sources))


def test_partial_import_and_snapshot_integrity(env):
    client, settings, _ = env
    task, audit = _document(env)
    assert task["stage"] == "staged_candidate", (task, audit)
    receipt = audit["semantic_audit"]
    assert receipt["quorum_required"] == 2
    (source,) = audit["quarantined_sources"]
    assert source["source_id"] == "p1_s2" and source["codes"] == ["MISSING_OBLIGATION"]
    assert audit["verification_diffs"][0]["quarantined"] is True
    key = task["task_id"]
    with Session(client.app.state.engine) as db:
        row = db.get(ZoneAMigrationTask, key)
        assert json.loads(row.batches[0].anchor_json)["_execution"]["partial_quarantine_enabled"]
        generated = json.loads(row.generated_payload_json)
        snapshot = json.loads(candidate_bytes(db, task["project_id"], key))
        assert snapshot["partial_coverage"] and snapshot["quarantined_sources"] == [source]
        for rows in (
            generated["candidates"],
            generated["mentions"],
            receipt["mentions_full"],
            audit["verified_mentions"],
            snapshot["mentions"],
            snapshot["candidates"],
            snapshot["semantic_mentions"],
        ):
            assert [item["start_line"] for item in rows] == [1]
        mention = db.scalar(select(ZoneAConceptMention).filter_by(version_id=task["version_id"]))
        mention.end_line = 2
        with pytest.raises(AppError, match="导入清单"):
            candidate_bytes(db, task["project_id"], key)
        db.rollback()
        for change in (
            dict(
                verification_diffs=[
                    dict(audit["verification_diffs"][0], code="FABRICATED_MAPPING_BLOCKED")
                ]
            ),
            dict(candidates=[dict(audit["candidates"][0], end_line=2)]),
            dict(
                candidates=[
                    dict(
                        audit["candidates"][0],
                        section_id=source["section_id"],
                        start_line=2,
                        end_line=2,
                    )
                ]
            ),
            dict(verification_diffs=[dict(audit["verification_diffs"][0], quarantined=False)]),
            dict(verified_mentions=[]),
            dict(business_questions=[{}]),
            dict(
                pending_verification_items=[
                    dict(source_id="p1_s2", code="INCOMPLETE", quarantined=True)
                ]
            ),
            dict(quarantined_sources=[dict(source, start_offset=-1)]),
        ):
            row.verification_payload_json = json.dumps(dict(audit, **change))
            with pytest.raises(AppError) as exc:
                candidate_bytes(db, task["project_id"], key)
            assert exc.value.code == "A_SNAPSHOT_MISMATCH"
    confirmed = confirm(client, settings, task)
    assert confirmed["stage"] == "import_confirmed"
    detail = client.get(ZONE + "/documents/" + task["doc_id"]).json()["data"]
    assert detail["structured_candidates"] == snapshot["candidates"]
    for item in (
        task,
        confirmed,
        detail,
        detail["latest_task"],
        *(
            client.get(ZONE + path).json()["data"]["items"][0]
            for path in ("/tree", "/migration-tasks")
        ),
    ):
        assert item["partial_quarantine"] and item["quarantined_count"] == 1
        assert item["quarantined_sources"] == [source]


@pytest.mark.parametrize("options", [dict(enabled=False), dict(question=True), dict(all_bad=True)])
def test_whole_document_block(env, options):
    task, audit = _document(env, **options)
    assert task["stage"] == "verify_warning", task
    assert not task["candidate_manifest_sha256"] and not task["partial_quarantine"]
    assert not any(d.get("quarantined") for d in audit["verification_diffs"])
    assert len(audit["candidates"]) == 2
    if options.get("question"):
        assert not audit["business_questions"]
        with Session(env[0].app.state.engine) as db:
            row = db.get(ZoneAMigrationTask, task["task_id"])
            assert json.loads(row.generated_payload_json)["business_questions"]


def test_mixed_findings_fail_closed():
    entry = dict(source_id="a", code="UNSUPPORTED_CLAIM")
    assert stage1_entry_quarantinable(dict(entry, findings=[dict(code="CLASSIFICATION_LOSS")]))
    for value in (
        None,
        {},
        dict(code="PHYSICAL_LEAK"),
        dict(code="MISSING_OBLIGATION", source_id="b"),
    ):
        assert not stage1_entry_quarantinable(dict(entry, findings=[value]))
    assert not stage1_entry_quarantinable(dict(entry, defect_codes=["UNKNOWN"]))


@pytest.mark.parametrize(
    "failure",
    [
        "FABRICATED_MAPPING_BLOCKED",
        "DOC_SENSITIVE_CONTENT",
        "CROSS_PIECE_SEMANTIC_DEFECT",
        "PARSER_WARNING",
        "INCOMPLETE",
        "missing_vote",
        "candidate",
        "mention",
        "failed_repair",
        "pending",
    ],
)
def test_local_defect_cannot_mask_other_failures(env, monkeypatch, failure):
    original = migration.Runner.audit_piece

    def audit_piece(runner, *args):
        outcome = original(runner, *args)
        first, last = outcome.spans
        if failure == "candidate":
            outcome.candidates[0]["end_line"] = last.end_line
        elif failure == "mention":
            mention_type = type(outcome.extraction.mentions[0])
            verified = mention_type.verified

            def straddling(self):
                row = verified(self)
                return dict(row, end_line=last.end_line)

            monkeypatch.setattr(mention_type, "verified", straddling)
        elif failure == "failed_repair":
            runner.incomplete_repair = True
        elif failure in ("missing_vote", "INCOMPLETE"):
            votes = next(iter(outcome.votes.values()))
            if failure == "missing_vote":
                del votes[last.source_id]
            else:
                votes[last.source_id].parts[0].verdict = "INCOMPLETE"
        else:
            entry = dict(source_id=last.source_id, code=failure, message="blocked")
            if failure == "CROSS_PIECE_SEMANTIC_DEFECT":
                entry["source_ids"] = [first.source_id, last.source_id]
            if failure == "pending":
                entry.pop("code")
            outcome.blocked.append(entry)
        return outcome

    monkeypatch.setattr(migration.Runner, "audit_piece", audit_piece)
    task, audit = _document(env)
    assert task["stage"] == "verify_warning", task
    assert not task["candidate_manifest_sha256"] and not task["partial_quarantine"]
    assert len(audit["candidates"]) == 2
    assert not any(d.get("quarantined") for d in audit["verification_diffs"])


def test_legacy_manifest_golden_bytes():
    version = SimpleNamespace(
        project_id="p",
        doc_id="d",
        version_id="v",
        version_number=1,
        content_sha256="content",
        parser_version="parser",
        normalized_text="text",
        sections_json="[]",
        lines_json="[]",
        outbound_hints_json="[]",
        parser_warnings_json="[]",
    )
    task = SimpleNamespace(
        project_id="p",
        doc_id="d",
        version_id="v",
        stale_ignored=False,
        stage="staged_candidate",
        generate_model="primary",
        verify_model="verifier",
        completed_stages_json='["generated","verified"]',
        verification_payload_json='{"final_status":"migrating","verified_mentions":[],"candidates":[]}',
    )
    db = SimpleNamespace(
        get=lambda model, key: task if model is ZoneAMigrationTask else version,
        scalars=lambda query: [],
    )
    expected = (
        b'{"candidates":[],"content_sha256":"content","doc_id":"d","format_version":1,'
        b'"generate_model":"primary","lines":[],"mentions":[],"normalized_text":"text",'
        b'"outbound_hints":[],"parser_version":"parser","parser_warnings":[],"project_id":"p",'
        b'"sections":[],"task_id":"t","verify_model":"verifier","version_id":"v","version_number":1}'
    )
    assert candidate_bytes(db, "p", "t") == expected


def test_legacy_snapshot_bytes(env):
    task, audit = run(env)
    with Session(env[0].app.state.engine) as db:
        row = db.get(ZoneAMigrationTask, task["task_id"])
        assert (
            "partial_quarantine_enabled" not in json.loads(row.batches[0].anchor_json)["_execution"]
        )
        raw = candidate_bytes(db, task["project_id"], row.task_id)
        assert not {"partial_coverage", "quarantined_sources"}.intersection(json.loads(raw))
        assert hashlib.sha256(raw).hexdigest() == task["candidate_manifest_sha256"]
        row.verification_payload_json = json.dumps(dict(audit, partial_quarantine=False))
        assert raw == candidate_bytes(db, task["project_id"], row.task_id)
