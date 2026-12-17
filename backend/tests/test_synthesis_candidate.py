"""S16.3 candidate checks on published A/B/C snapshots before any proposal is created."""

import pytest
from native_adp_helpers import MAPPING as MAP
from native_adp_helpers import ONTOLOGY as ONT
from native_adp_helpers import commit_adp, native_files, prepare
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_document_snapshots import kb as kb
from test_evidence_ledger import pair, rule, step
from test_zone_b_publication import warehouse as warehouse

from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.distillation import evidence_ledger as ledger
from semantica_agent.modules.distillation.synthesis_candidate import validate_candidate
from semantica_agent.modules.semantics.batch_validator import BatchFileChangeInput


def _air_docs():
    return {f["file_path"]: f["yaml_content"] for f in native_files()}


def _merge(db, run, settings):
    locations = db.scalars(
        select(ledger.Evidence.fingerprint).where(ledger.Evidence.run_id == run.run_id)
    ).all()
    for status in ("EXTRACTED", "VERIFIED", "MERGED"):
        ledger.change(
            db,
            run,
            {key: [step(rule(), status)] for key in locations},
            user_id=run.user_id,
            settings=settings,
            expected_version=run.version,
        )
    run.phase = "merged"
    db.flush()


def test_only_a_complete_run_can_validate_a_knowledge_candidate(kb):
    engine, run, uid = pair(kb)

    with create_session_factory(engine).begin() as db:
        run = db.get(ledger.Run, run.run_id)
        args = dict(
            user_id=uid,
            settings=kb[1],
            changes=[BatchFileChangeInput(ONT, "create", yaml_content=_air_docs()[ONT])],
        )
        with pytest.raises(AppError) as error:
            validate_candidate(db, run, **args)
        assert error.value.code == "SYNTHESIS_UNRESOLVED"
        _merge(db, run, kb[1])
        run.phase = "reducing"
        with pytest.raises(AppError, match="尚未核实"):
            validate_candidate(db, run, **args)
        run.phase = "merged"
        result = validate_candidate(db, run, **args)
        assert result.valid and len(result.manifest_sha256) == 64
        assert result.base_commits == {ONT: None}
        assert run.proposal_id is None and run.revision is None


def test_rechecks_ledger_blockers_and_forbids_mapping_in_knowledge_only(kb):
    engine, run, uid = pair(kb)
    with create_session_factory(engine).begin() as db:
        run = db.get(ledger.Run, run.run_id)
        args = dict(
            user_id=uid,
            settings=kb[1],
            changes=[BatchFileChangeInput(ONT, "create", yaml_content=_air_docs()[ONT])],
        )
        run.phase = "merged"
        db.flush()
        with pytest.raises(AppError, match="尚未核实"):
            validate_candidate(db, run, **args)
        _merge(db, run, kb[1])
        run.blocker = "待核实否定条件"
        with pytest.raises(AppError, match="尚未核实"):
            validate_candidate(db, run, **args)
        run.blocker = None
        db.flush()
        args["changes"].append(BatchFileChangeInput(MAP, "create", yaml_content=_air_docs()[MAP]))
        with pytest.raises(AppError) as blocked:
            validate_candidate(db, run, **args)
        assert blocked.value.code == "SEMANTIC_SCHEMA_VIOLATION"
        assert "纯知识项目" in blocked.value.message


def test_three_layers_change_together_and_unedited_consumers_must_still_resolve(warehouse):
    from test_agent_runners_and_probes import PLAT_LITELLM_SECRET
    from test_document_migration import _FakeDualModelClient
    from test_document_snapshots import publish_version
    from test_frozen_sources import publish

    from semantica_agent.modules.distillation.frozen_sources import freeze_sources
    from semantica_agent.modules.projects.models import Project

    client = warehouse[0]
    state = client.app.state
    state.zone_a_migration_client = _FakeDualModelClient()
    assert client.put(
        "/api/v1/admin/platform-sk",
        json=dict(
            base_url="https://litellm-gateway.internal.corp/v1",
            api_key=PLAT_LITELLM_SECRET,
            secret_action="replace",
            default_distill_model="qwen-plus",
            default_verify_model="qwen-max",
            expected_version=1,
        ),
    ).is_success
    publish_version(client, state.settings, "有效订单", "proj_dw")
    prepare(warehouse)
    commit_adp(client, native_files())
    params = publish(client, "proj_dw")
    args = dict(user_id=params["user_id"], settings=state.settings)
    run = ledger.discover(
        engine=state.engine,
        **args,
        frozen=freeze_sources(**params),
        target="有效订单",
        task_id="task",
    )
    changes = [
        BatchFileChangeInput(
            path,
            "update",
            yaml_content=content.replace("concept:air__order_code", "concept:air__order_no"),
        )
        for path, content in _air_docs().items()
    ]
    with Session(state.engine) as db, db.begin():
        run = db.get(ledger.Run, run.run_id)
        _merge(db, run, state.settings)
        result = validate_candidate(db, run, changes=changes, **args)
        assert result.valid and len(result.prepared_files) == 3
        with pytest.raises(AppError) as error:
            validate_candidate(db, run, changes=changes[:1], **args)
        assert error.value.status_code == 422
        issues = error.value.data["issues"]
        assert any(issue["file_path"] == MAP and issue["unedited_downstream"] for issue in issues)
        assert db.get(Project, "proj_dw").git_head == run.frozen["base_c_commit"]


def test_no_evidence_remains_blocked_even_after_clearing_the_task_reason(kb):
    engine, base, uid = pair(kb)
    empty = ledger.discover(
        engine, kb[1], user_id=uid, frozen=base.frozen, target="未收录概念", task_id="no-mentions"
    )
    with create_session_factory(engine).begin() as db:
        run = db.get(ledger.Run, empty.run_id)
        run.phase, run.blocker = "merged", None
        with pytest.raises(AppError) as blocked:
            validate_candidate(
                db,
                run,
                user_id=uid,
                settings=kb[1],
                changes=[BatchFileChangeInput(ONT, "create", yaml_content=_air_docs()[ONT])],
            )
        assert blocked.value.code == "SYNTHESIS_UNRESOLVED"


def test_rechecks_scope_run_version_and_withdrawal_before_preparing_files(kb):
    from test_document_snapshots import ZONE
    from test_zone_c_git_commit import _seed_user_headers

    engine, initial, uid = pair(kb)
    client, settings = kb
    _seed_user_headers(settings, user_id="outside", username="reader", role_id="user")
    args = dict(
        settings=settings,
        changes=[BatchFileChangeInput(ONT, "create", yaml_content=_air_docs()[ONT])],
    )
    with create_session_factory(engine).begin() as db:
        run = db.get(ledger.Run, initial.run_id)
        _merge(db, run, settings)
        with pytest.raises(AppError) as stale:
            validate_candidate(db, initial, user_id=uid, **args)
        assert stale.value.code == "SYNTHESIS_UNRESOLVED"
        with pytest.raises(AppError) as denied:
            validate_candidate(db, run, user_id="outside", **args)
        assert denied.value.status_code == 403
        source = db.scalar(select(ledger.Evidence).where(ledger.Evidence.run_id == run.run_id))
        doc_id = source.anchor["doc_id"]
    assert client.patch(
        ZONE + "/documents/" + doc_id + "/flags", json={"is_deprecated": True}
    ).is_success
    with create_session_factory(engine).begin() as db, pytest.raises(AppError) as expired:
        validate_candidate(db, run, user_id=uid, **args)
    assert expired.value.code == "A_EVIDENCE_STALE"
