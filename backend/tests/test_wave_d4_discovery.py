from types import SimpleNamespace
from unittest.mock import patch

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from test_document_snapshots import confirm
from test_document_snapshots import kb as kb

from semantica_agent.db.base import Base
from semantica_agent.modules.distillation import evidence_ledger as ledger
from semantica_agent.modules.distillation import synthesis_draft as sd
from semantica_agent.modules.distillation import synthesis_preview as sp
from semantica_agent.modules.distillation import synthesis_router as sr
from semantica_agent.modules.distillation import synthesis_tasks as st
from semantica_agent.modules.distillation.evidence_identity import Narrative, semantic_fingerprint
from semantica_agent.modules.distillation.models import DistillationProposal
from semantica_agent.modules.distillation.target_triage import (
    ELIGIBLE,
    NAVIGATION_ONLY,
    PHYSICAL_ONLY,
    REQUIRE_DISPLAY_LABEL,
    REVIEW_REQUIRED,
    TRIAGE_VERSION,
    TargetTriageDecision,
    classify_target,
    is_safe_public_label,
)
from semantica_agent.modules.iam.usecases import _utc_now

ZONE = "/api/v1/knowledge/proj_kb/zone-a"
TASKS = "/api/v1/distillation/proj_kb/synthesis-tasks"


def _occurrence(mention_id, **values):
    return {"mention_id": mention_id, **values}


def test_target_triage_real_s04_shapes_and_precedence():
    from itertools import combinations, permutations

    note = dict(statement_type="skip", mention_role="note", triage_category="SKIP_DISTILL")
    samples = [
        _occurrence(
            "m1", **note, summary_claim="| 物理字段 | `col_a` |", _source_kind="FIELD_SOURCE"
        ),
        _occurrence(
            "m2", **note, text="See Appendix", summary_claim="See Appendix", _source_kind=None
        ),
        _occurrence(
            "m3",
            statement_type="definition",
            mention_role="primary_def",
            triage_category="DEFINITIONAL",
            summary_claim="# Example label is defined as a unique group",
        ),
        _occurrence(
            "m4",
            statement_type="enum",
            mention_role="enum_dict",
            triage_category="ENUM",
            summary_claim="Enumerated status values",
        ),
        _occurrence(
            "m5", **note, summary_claim="[Example](doc.md)", _source_kind="NAVIGATION_PREVIEW"
        ),
    ]
    labels = {
        "样本": ELIGIBLE,
        "Example label": ELIGIBLE,
        "field_alpha": REQUIRE_DISPLAY_LABEL,
        "col_a": REQUIRE_DISPLAY_LABEL,
    }
    singletons = {("m1",): PHYSICAL_ONLY, ("m5",): NAVIGATION_ONLY}
    for size in range(len(samples) + 1):
        for group in combinations(samples, size):
            ids = tuple(row["mention_id"] for row in group)
            for label, substantive in labels.items():
                # Only a definition or enum can override an otherwise ambiguous mix.
                expected = (
                    substantive
                    if {"m3", "m4"}.intersection(ids)
                    else singletons.get(ids, REVIEW_REQUIRED)
                )
                decision = classify_target(label, group)
                assert decision.disposition == expected
                assert decision.classifier_version == TRIAGE_VERSION
                assert decision.mention_ids == ids
                for order in permutations(group):
                    assert classify_target(label, order) == decision


def test_apply_target_triage_is_linear_without_global_id_copying(monkeypatch):
    copied = []
    original = TargetTriageDecision.as_dict

    def counted(self):
        data = original(self)
        copied.append(len(data["mention_ids"]))
        return data

    monkeypatch.setattr(TargetTriageDecision, "as_dict", counted)
    docs = {str(i): {"terms": ["field_alpha"]} for i in range(100)}
    rows = [
        {
            "doc_id": key,
            "mention_id": f"m{key}",
            "normalized_term": "field_alpha",
            "statement_type": "skip",
            "mention_role": "note",
            "triage_category": "SKIP_DISTILL",
            "_source_kind": "FIELD_SOURCE",
        }
        for key in docs
    ]
    st._apply_target_triage(docs, rows)
    assert copied == []
    assert all(len(doc["_d4_triage"][0]["mention_ids"]) == 1 for doc in docs.values())


def test_is_safe_public_label_rejects_equivalent_fullwidth_and_embedded_physical():
    assert not is_safe_public_label("Alpha", " ALPHA ")
    assert not is_safe_public_label("col_a", "   ")
    assert not is_safe_public_label("col_a", "ｃｏｌ＿ａ")
    assert is_safe_public_label("col_a", "col_a name")
    assert is_safe_public_label("Alpha", "field_beta")
    assert not is_safe_public_label("col_a", "zone-a/secret.md")
    assert not is_safe_public_label("col_a", "https://internal.example/doc")
    assert not is_safe_public_label("col_a", "sk-secret1234567890")
    assert is_safe_public_label("col_a", "Example label")


def test_preview_start_incremental_and_empty_scope_behavior(kb):
    from test_document_migration import _FakeDualModelClient
    from test_frozen_sources import publish

    client, settings = kb
    row = "| `col_a` | `db_x.tbl_y` |"

    class Client(_FakeDualModelClient):
        def generate_structured_candidates(self, **kwargs):
            result = super().generate_structured_candidates(**kwargs)
            lines = kwargs["lines"]
            result["mentions"][0].update(
                section_id=lines[-1]["section_id"],
                start_line=4,
                end_line=4,
                normalized_term="col_a",
                summary_claim=row,
                triage_category="SKIP_DISTILL",
                mention_role="note",
                statement_type="skip",
                applicable_scope="",
                unresolved_terms=[],
            )
            return result

    client.app.state.zone_a_migration_client = Client()
    doc_phys = client.post(
        ZONE + "/documents",
        files=[
            (
                "files",
                (
                    "phys.md",
                    f"# Title\n| field | table |\n|---|---|\n{row}\n".encode(),
                    "text/markdown",
                ),
            )
        ],
    ).json()["data"]["items"][0]
    task_phys = client.post(f"{ZONE}/migration-tasks/{doc_phys['task_id']}/run").json()["data"]
    confirm(client, settings, task_phys)
    publish(client)

    full_preview = client.post(TASKS + "/preview", json={"mode": "full"})
    assert full_preview.status_code == 200, full_preview.text
    full_data = full_preview.json()["data"]
    assert full_data["targets"] == []
    assert full_data["target_count"] == 0

    full_start = client.post(
        TASKS,
        json={
            "mode": "full",
            "preview_digest": full_data["preview_digest"],
            "idempotency_key": "filtered-zero",
        },
    )
    assert full_start.status_code == 200, full_start.text
    task_id = full_start.json()["data"]["task_id"]
    with Session(client.app.state.engine) as db:
        runs = db.scalars(select(ledger.Run).filter_by(task_id=task_id)).all()
        assert runs == []

    with Session(client.app.state.engine) as db, db.begin():
        task_row = db.get(st.Task, task_id)
        legacy_deps = {
            k: {"version": v["version"], "sha": v["sha"], "terms": v["terms"]}
            for k, v in task_row.dependencies.items()
        }
        task_row.dependencies = legacy_deps

    inc_unchanged = client.post(
        TASKS + "/preview",
        json={"mode": "incremental", "baseline_task_id": task_id},
    ).json()["data"]
    assert inc_unchanged["target_documents"] == 0
    assert inc_unchanged["targets"] == []
    assert (
        client.post(
            TASKS,
            json={
                "mode": "incremental",
                "baseline_task_id": task_id,
                "preview_digest": inc_unchanged["preview_digest"],
                "idempotency_key": "inc-unchanged",
            },
        ).status_code
        == 409
    )

    with Session(client.app.state.engine) as db, db.begin():
        task_row = db.get(st.Task, task_id)
        deps = dict(task_row.dependencies)
        changed_entry = dict(deps[doc_phys["doc_id"]])
        changed_entry["version"] = "legacy-old-ver"
        deps[doc_phys["doc_id"]] = changed_entry
        task_row.dependencies = deps

    inc_changed = client.post(
        TASKS + "/preview",
        json={"mode": "incremental", "baseline_task_id": task_id},
    ).json()["data"]
    assert inc_changed["target_documents"] == 1
    assert inc_changed["targets"] == []

    orig_read = st.frozen_sources._read

    def read_with_empty_doc(*args, **kwargs):
        frozen, view = orig_read(*args, **kwargs)
        patched_docs = dict(view.manifest["documents"])
        patched_docs["doc_empty_only"] = {
            "version_id": "v_empty",
            "snapshot_sha256": "0" * 64,
        }
        patched_view = SimpleNamespace(
            a_recall_enabled=view.a_recall_enabled,
            manifest={**view.manifest, "documents": patched_docs},
        )
        return frozen, patched_view

    with patch.object(st.frozen_sources, "_read", side_effect=read_with_empty_doc):
        empty_sel_preview = client.post(
            TASKS + "/preview",
            json={"mode": "selected", "doc_ids": ["doc_empty_only"]},
        ).json()["data"]
        assert empty_sel_preview["targets"] == []
        empty_sel_start = client.post(
            TASKS,
            json={
                "mode": "selected",
                "doc_ids": ["doc_empty_only"],
                "preview_digest": empty_sel_preview["preview_digest"],
                "idempotency_key": "empty-selected",
            },
        )
        assert empty_sel_start.status_code == 409

    def read_zero_mentions(*args, **kwargs):
        frozen, view = orig_read(*args, **kwargs)
        patched_view = SimpleNamespace(
            a_recall_enabled=view.a_recall_enabled,
            manifest={**view.manifest, "mentions": []},
        )
        return frozen, patched_view

    with patch.object(st.frozen_sources, "_read", side_effect=read_zero_mentions):
        zero_preview = client.post(TASKS + "/preview", json={"mode": "full"})
        assert zero_preview.status_code == 200, zero_preview.text
        zero_start = client.post(
            TASKS,
            json={
                "mode": "full",
                "preview_digest": zero_preview.json()["data"]["preview_digest"],
                "idempotency_key": "zero-mentions",
            },
        )
        assert zero_start.status_code == 409


def test_router_materialize_and_rebase_enforce_labels_and_attribute_offending_peer(monkeypatch):
    # These narrative claims have no SQL variants or backing document store.
    monkeypatch.setattr(sd, "_document_texts", lambda *args: ({}, {}))
    monkeypatch.setattr(sd, "_separate_variants", lambda claims, texts: claims)
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)

    with Session(engine) as db, db.begin():
        prop = DistillationProposal(
            proposal_id="prop-rebase",
            project_id="p",
            source="migration",
            title="t",
            evidence_fingerprint="fp",
            created_by_user_id="u",
            created_by_username="u",
            created_at=_utc_now(),
            updated_at=_utc_now(),
        )
        db.add(prop)

        def make_run(rid, target, *, previous_id=None, task_id="task-1", proposal_id=None):
            row = ledger.Run(
                run_id=rid,
                project_id="p",
                user_id="u",
                source="migration",
                task_id=task_id,
                target=target,
                frozen={"project_id": "p", "project_type": "warehouse"},
                phase="merged",
                proposal_id=proposal_id,
                revision=1 if proposal_id else None,
                previous_id=previous_id,
            )
            db.add(row)
            return row

        def add_evidence(run_row, label):
            stmt = Narrative(
                target=run_row.target,
                statement_type="process",
                business_domain="Example",
                display_label=label,
                assertion="Read this example.",
            )
            ev = ledger.Evidence(
                run_id=run_row.run_id,
                fingerprint=run_row.run_id,
                anchor={"doc_id": "d", "version_id": "v", "start_line": 1, "end_line": 1},
                mentions=[],
                rules=[
                    {
                        "rule": stmt.model_dump(),
                        "fingerprint": semantic_fingerprint(stmt),
                        "status": "MERGED",
                    }
                ],
                status="MERGED",
                required=True,
                reason="test",
            )
            db.add(ev)

        r_fullwidth = make_run("r-fw", "zone-a/a.md", task_id="t-fw")
        add_evidence(r_fullwidth, "zone-a/a.md")
        r_embedded = make_run("r-emb", "https://example.test/x", task_id="t-emb")
        add_evidence(r_embedded, "https://example.test/x")
        db.flush()

        with patch.object(sr, "_run_restricted", return_value=set()):
            assert sr._public_target(db, r_fullwidth) == "待核实业务名称"
            assert sr._public_target(db, r_embedded) == "待核实业务名称"

        visits = 0

        class CountingClaims(dict):
            def values(self):
                nonlocal visits
                for item in super().values():
                    visits += 1
                    yield item

        many_runs = [make_run(f"r-lin-{i}", f"Alpha{i}", task_id="t-lin") for i in range(50)]
        for idx, row in enumerate(many_runs):
            add_evidence(row, "zone-a/bad.md" if idx == 0 else None)
        db.flush()
        raw_claims = sd._claims(db, many_runs)
        with (
            patch.object(sd, "lock_project"),
            patch.object(sd, "reauthorize"),
            patch.object(sd, "coverage", return_value={"blocked": False}),
            patch.object(sd, "_claims", return_value=CountingClaims(raw_claims)),
            patch.object(sd, "_load_baseline_file_records", return_value={}),
            patch.object(sr, "_run_restricted", return_value=set()),
            patch.object(sd, "_excluded_by_target", return_value={}),
        ):
            assert sd.materialize(db, many_runs[-1], settings=None, user_id="u") is None
            assert visits == 2 * len(many_runs)
            assert many_runs[0].phase == "blocked"
            assert many_runs[-1].phase == "merged"

        r_ord = make_run("r-ord", "Alpha", task_id="t-ord")
        add_evidence(r_ord, "zone-a/bad.md")
        db.flush()
        with (
            patch.object(sd, "lock_project"),
            patch.object(sd, "reauthorize"),
            patch.object(sd, "coverage", return_value={"blocked": False}),
            patch.object(sd, "_load_baseline_file_records", return_value={}),
            patch.object(sr, "_run_restricted", return_value=set()),
            patch.object(sd, "_excluded_by_target", return_value={}),
        ):
            assert sd.materialize(db, r_ord, settings=None, user_id="u") is None
            assert r_ord.phase == "blocked"
            assert r_ord.blocker == "目标显示名称需要人工核对"

        r_batch_clean = make_run("r-bc", "Alpha", task_id="t-batch")
        r_batch_bad = make_run("r-bb", "zone-a/bad.md", task_id="t-batch")
        add_evidence(r_batch_clean, None)
        add_evidence(r_batch_bad, None)
        db.flush()
        with (
            patch.object(sd, "lock_project"),
            patch.object(sd, "reauthorize"),
            patch.object(sd, "coverage", return_value={"blocked": False}),
            patch.object(sd, "_load_baseline_file_records", return_value={}),
            patch.object(sr, "_run_restricted", return_value=set()),
            patch.object(sd, "_excluded_by_target", return_value={}),
        ):
            assert sd.materialize(db, r_batch_clean, settings=None, user_id="u") is None
            assert r_batch_bad.phase == "blocked"
            assert r_batch_bad.blocker == "目标显示名称需要人工核对"
            assert r_batch_clean.phase == "merged" and r_batch_clean.blocker is None

        r_old = make_run("r-old", "Alpha", task_id="t-reb", proposal_id="prop-rebase")
        r_live = make_run(
            "r-live", "Alpha", previous_id="r-old", task_id="t-reb-live", proposal_id="prop-rebase"
        )
        r_peer = make_run("r-peer", "zone-a/bad.md", task_id="t-reb", proposal_id="prop-rebase")
        add_evidence(r_old, None)
        add_evidence(r_live, None)
        add_evidence(r_peer, None)
        db.flush()

        with (
            patch.object(sd, "lock_project"),
            patch.object(sd, "reauthorize"),
            patch.object(sd, "coverage", return_value={"blocked": False}),
            patch.object(sd, "_load_baseline_file_records", return_value={}),
            patch.object(sr, "_run_restricted", return_value=set()),
            patch.object(sd, "_excluded_by_target", return_value={}),
            patch(
                "semantica_agent.modules.distillation.synthesis_records.verify_run_origin",
                return_value=None,
            ),
        ):
            sp.rebase_preview(db, r_live, settings=SimpleNamespace(), user_id="u")
            assert r_peer.phase == "blocked"
            assert r_peer.blocker == "目标显示名称需要人工核对"
            assert r_live.blocker == "同提案其他目标的显示名称需要人工核对"
