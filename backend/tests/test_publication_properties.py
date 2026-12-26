"""Properties of pinned document snapshots and their incremental comparison."""

import json
from datetime import UTC, datetime
from hashlib import sha256
from itertools import permutations, product
from types import SimpleNamespace

import pytest
from pydantic import BaseModel, ConfigDict, ValidationError
from test_document_snapshots import kb as kb
from test_document_snapshots import publish_version, stage

from semantica_agent.core.envelope import project_row
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.builds.diff import compare
from semantica_agent.modules.builds.document_policy import pending_migrations
from semantica_agent.modules.builds.sources import _index_evidence
from semantica_agent.modules.documents.models import ZoneADocument, ZoneAMigrationTask
from semantica_agent.modules.documents.snapshots import _snapshot_ref
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.semantics.baselines import base_c_commit, load_baseline_file_records
from semantica_agent.modules.semantics.batch_validator import (
    BaselineFileRecord,
    BatchFileChangeInput,
    frozen_manifest_matches,
    manifest_digest,
    validate_zone_c_batch_overlay,
)
from semantica_agent.modules.semantics.models import ZoneCFile
from semantica_agent.modules.semantics.validator import load_zone_c


def test_row_projection_checks_computed_fields_and_never_reads_unlisted_payloads():
    class Summary(BaseModel):
        model_config = ConfigDict(extra="allow")
        name: str
        count: int
        model: str
        row: int

    class Record:
        name = "sales"
        model = "old"
        row = -1
        raw_tables_json = "not a response field"

        @property
        def count(self):
            raise AssertionError("The computed count takes precedence")

    row = Record()
    for n in (0, 1, 100):
        summary = project_row(Summary, row, count=n, model="new", row=n + 1)
        assert summary.model_dump() == dict(name="sales", count=n, model="new", row=n + 1)
        assert project_row(Summary, row, count=n).model_dump() == dict(
            name="sales", count=n, model="old", row=-1
        )
    with pytest.raises(ValidationError):
        project_row(Summary, row, count="invalid")
    with pytest.raises(TypeError):
        project_row(Summary, row, count=1, raw_tables_json="unexpected")


def test_imported_file_versions_match_the_same_sorted_baseline_in_every_order(kb):
    client, _ = kb
    with create_session_factory(client.app.state.engine)() as session:
        project = session.get(Project, "proj_kb")
        assert base_c_commit(session, project) == "empty_tree"
        versions = [(f"ontology/{name}.ontology.yaml", name * 40) for name in "cab"]
        now = datetime.now(UTC)
        for path, version in versions:
            session.add(
                ZoneCFile(
                    file_id=version,
                    project_id=project.project_id,
                    file_path=path,
                    layer="ontology",
                    template_version=1,
                    yaml_content="{}",
                    content_sha256=sha256(b"{}").hexdigest(),
                    commit_sha=version,
                    updated_by="fixture",
                    created_at=now,
                    updated_at=now,
                )
            )
        session.flush()
        expected = sha256(json.dumps(sorted(versions), separators=(",", ":")).encode()).hexdigest()
        assert base_c_commit(session, project) == expected[:16]
        records = load_baseline_file_records(session, project.project_id)
        for order in permutations(records.items()):
            assert base_c_commit(session, project, dict(order)) == expected[:16]


def test_evidence_index_preserves_shared_anchors_conflicts_and_target_replacements():
    for direct, manual, conflict in product((None, "a", "b"), repeat=3):
        items = [
            dict(target_ref=direct, doc_id="doc_x", version_id="v1"),
            dict(target_ref=manual, source_type="manual"),
        ]
        sides = dict(
            target_ref=conflict,
            side_a=dict(source_ref="doc_x@v2#1-2"),
            side_b=dict(doc_id="doc_y", version_id="v3"),
        )
        revision = SimpleNamespace(
            evidence_refs_json='["doc_any@v0"]',
            evidence_items_json=json.dumps(items),
            conflicts_json=json.dumps([sides]),
        )
        shared, targets, lines = _index_evidence(revision)
        assert targets.keys() == {direct, manual, conflict} - {None}
        for surviving in ((), ("a",), ("b",), ("a", "b")):
            expected = {("doc_any", "v0")}
            if direct is None or direct in surviving:
                expected.add(("doc_x", "v1"))
            if conflict is None or conflict in surviving:
                expected.update({("doc_x", "v2"), ("doc_y", "v3")})
            assert shared.union(*(targets.get(ref, ()) for ref in surviving)) == expected
            for ref in surviving:
                assert lines.get(ref, []) == [item for item in items if item["target_ref"] == ref]


def _release(scopes, edited):
    active = [(f"d{i:04d}", f"v{i}_{int(i in edited)}", "a" * 64) for i in range(len(scopes))]
    mentions = [
        dict(
            mention_id="m" + version,
            doc_id=doc,
            normalized_term=" ORDER " if i % 2 else "order",
            business_domain=domain,
            applicable_scope=scope,
        )
        for i, ((doc, version, _), (domain, scope)) in enumerate(zip(active, scopes, strict=True))
    ]
    return dict(
        project_id="kb",
        a_version=_snapshot_ref("kb", len(active) + len(edited), active),
        b_version=None,
        scope_hash="same",
        documents={d: dict(version_id=v, snapshot_sha256=h) for d, v, h in active},
        graph=[],
        evidence={},
        quarantine={},
        reviews={},
        mentions=mentions,
    )


def test_changed_mention_scope_is_a_symmetric_wildcard_in_both_dimensions():
    project = Project(project_id="kb", project_type="knowledge_only")
    scopes = list(product(("", "航旅", "酒店"), ("", "国内", "国际")))
    before = _release(scopes, set())
    for mask in range(1 << len(scopes)):
        edited = {i for i in range(len(scopes)) if mask & (1 << i)}
        after = _release(scopes, edited)
        affected = {f"d{i:04d}" for i in edited}
        for i, (domain, scope) in enumerate(scopes):
            for j in edited:
                other_domain, other_scope = scopes[j]
                if domain and other_domain and domain != other_domain:
                    continue
                if scope and other_scope and scope != other_scope:
                    continue
                affected.add(f"mv{i}_0")
                if i in edited:
                    affected.add(f"mv{i}_1")
        report = compare(None, project, before, after)
        assert report["affected"] == sorted(affected), edited
        assert not report["disabled"]


def test_only_confirmed_replacements_retire_terminal_migrations(kb):
    client, settings = kb
    old = stage(client, "旧版")
    current = publish_version(client, settings, "新版")
    versions = [None, old["version_id"], current["version_id"]]
    with create_session_factory(client.app.state.engine)() as db:
        task = db.get(ZoneAMigrationTask, old["task_id"])
        document = db.get(ZoneADocument, old["doc_id"])
        for state, phase, latest, published in product(
            ("pending", "migrating", "synced", "failed"),
            ("queued", "generated", "staged_candidate", "stale_ignored"),
            versions,
            versions,
        ):
            task.status, task.stage = state, phase
            document.latest_version_id, document.published_version_id = latest, published
            db.flush()
            active = state in {"pending", "migrating"}
            retired = (state, phase) in {
                ("migrating", "staged_candidate"),
                ("migrating", "stale_ignored"),
            } and latest == published == current["version_id"]
            assert pending_migrations(db, "proj_kb") == int(active and not retired)
            assert pending_migrations(db, "other") == 0


def test_approval_covers_every_file_path_operation_body_and_baseline_in_any_order():
    for deletion in (False, True):
        entries = []
        for i, action in enumerate(("create", "update", "delete" if deletion else "update")):
            body = "" if action == "delete" else f"# 主题{i}\n\n正文\n"
            entries.append(
                dict(
                    file_path=f"knowledge/air/rule_{i}.md",
                    operation=action,
                    base_commit=None if action == "create" else str(i) * 40,
                    yaml_content=body,
                    content_sha256=sha256(body.encode()).hexdigest(),
                )
            )
        digest = manifest_digest(entries)
        previous = "# 旧版\n\n归档正文\n"
        baseline = {
            path: BaselineFileRecord(
                path, previous, entry["base_commit"], load_zone_c(path, previous)
            )
            for entry in entries[1:]
            for path in (entry["file_path"],)
        }
        for order in permutations(entries):
            assert frozen_manifest_matches(list(order), digest)
            result = validate_zone_c_batch_overlay(
                baseline_files=baseline,
                project_type="warehouse",
                changes=[
                    BatchFileChangeInput(f["file_path"], f["operation"], f["yaml_content"])
                    for f in order
                ],
            )
            assert result.valid, result.issues
            assert result.manifest_sha256 == digest
            assert result.manifest_version == ("v2" if deletion else "v1")
            for key in entries[0]:
                changed = [dict(order[0], **{key: str(order[0][key]) + "X"}), *order[1:]]
                assert not frozen_manifest_matches(changed, digest)
