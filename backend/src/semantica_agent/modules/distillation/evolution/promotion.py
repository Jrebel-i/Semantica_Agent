"""Plan a single reviewed promotion against a pinned, authorized warehouse release."""

import json
from dataclasses import dataclass, replace
from hashlib import sha256

from sqlalchemy import select

from semantica_agent.core.errors import AppError

from ...builds.delivery_identity import matches_snapshot
from ...builds.policy import baseline
from ...builds.release_projection import project_release
from ...builds.usecases import check_scope, current_id
from ...builds.views import live_source_restrictions
from ...iam.authz import require_permission
from ...iam.usecases import _utc_now, resolve_job_actor
from ...projects.models import Project
from ...projects.pg_scope import authorize_evolution_scope
from ...semantics.asset_operations import (
    BindConcept,
    EnsureDataset,
    EnsureLogicalField,
    PatchIntent,
    PromotePendingMetric,
    PromotionEquivalenceChecks,
)
from ...semantics.baselines import load_baseline_file_records
from ...semantics.ledger import analyze
from ...semantics.mapping_types import build_assets
from ...semantics.native import ontology_data
from ...semantics.promotions import (
    CHECK_NAMES,
    derived_bindings,
    equivalence_checks,
    expression_columns,
    pending_history,
    proof_digest,
    reviewed_expectations,
    reviewed_operand,
    upstream_verified,
)
from ...warehouse.grain import load_grain_declarations, resolve_grain_proof
from ...warehouse.lineage_features import published_features
from ...warehouse.models import ZoneBTableSnapshot
from ...warehouse.publication import latest_success
from ..models import DistillationRevision
from .compiler import CompiledPatchResult, SemanticPatchCompiler
from .semantic_diff import build_semantic_diff


@dataclass(frozen=True)
class PromotionPlan:
    ref: str
    original: dict
    equivalence_checks: dict
    blockers: list[str]
    patch: CompiledPatchResult | None = None

    @property
    def ready(self):
        return not self.blockers and self.patch is not None and self.patch.valid

    @property
    def semantic_diffs(self):
        return self.patch.semantic_diff.semantic_diffs if self.patch else []


class PromotionPlanner:
    """The client may describe the candidate. Only frozen server data establishes proof."""

    def __init__(self, db, project_id, actor_user_id, settings):
        self.db = db
        self.pid = project_id
        self.uid = actor_user_id
        self.settings = settings

    def _load(self):
        db, pid = self.db, self.pid
        authorize_evolution_scope(db, project_id=pid, actor_user_id=self.uid)
        self.actor = resolve_job_actor(db, user_id=self.uid, project_id=pid, job_id="promotion")
        require_permission(self.actor, "distill:manage", project_id=pid)
        require_permission(self.actor, "knowledge:assets", project_id=pid)
        self.project = db.get(Project, pid)
        release = current_id(db, pid)
        batch = latest_success(db, pid)
        if not release or not batch or self.project.project_type != "warehouse":
            raise AppError.conflict("PROMOTION_NOT_READY", "缺少已发布的数仓快照")
        self.view = project_release(baseline(db, pid, release))
        check_scope(db, self.settings, pid, self.view)
        self.files = load_baseline_file_records(db, pid)
        if (
            not matches_snapshot(
                db, pid, self.view["b_version"], batch.batch_id, release_id=release
            )
            or (self.project.git_head or "empty_tree") != self.view["c_commit"]
            or {p: sha256(f.yaml_content.encode()).hexdigest() for p, f in self.files.items()}
            != self.view.get("c_file_sha256", {})
        ):
            raise AppError.conflict("PROMOTION_STALE", "请先发布最新 B/C 基线")
        # Freeze a new physical proof against the actual delivery, keeping the release immutable.
        self.batch = batch
        _, restricted = live_source_restrictions(
            db, self.pid, self.view, actor_user_id=self.uid, permission="distill:manage"
        )
        self.blocked = set(restricted)

    def discover(self):
        self._load()
        visible = {
            n["id"] for n in self.view["graph"] if n["kind"] == "pending_metric"
        } - self.blocked
        return {
            item["ref"]: dict(item, file_path=path)
            for path, f in self.files.items()
            if path.startswith("ontology/")
            for item in ontology_data(f.structured_doc).get("pending_metrics", [])
            if item["ref"] in visible
        }

    def _reviewed_fields(self, original, model, dataset):
        if not dataset:
            return {}
        label = reviewed_operand(original["business_formula"])
        assets = build_assets(
            {p: f.structured_doc for p, f in self.files.items()}, include_yaml=False
        )
        dataset_id = f"{model.structured_doc['name']}.{dataset['name']}"
        mapped = set()
        labeled = set()
        for asset in assets.values():
            if asset.kind == "field" and asset.payload.get("display_name") == label:
                labeled.add(asset.ref)
            if asset.kind != "binding":
                continue
            binding = asset.payload
            concept = assets[binding["concept_ref"]]
            if (
                concept.file_path != original["file_path"]
                or concept.payload["display_name"] != label
            ):
                continue
            if (
                binding.get("filter_predicate")
                or len(binding["fields"]) != 1
                or asset.ref in self.blocked
            ):
                return {}
            mapped.add(f"field:{asset.dataset}.{asset.field}")
        matches = mapped or labeled
        if len(matches) != 1:
            return {}
        field = assets[next(iter(matches))]
        if (
            field.dataset != dataset_id
            or field.ref in self.blocked
            or field.payload["expression"].get("nonportable_dialects")
        ):
            return {}
        return {field.field: f"{field.table_ref}.{field.column}"}

    def plan(self, operation: PromotePendingMetric, proof: dict, meaning: dict, setup=()):
        if not isinstance(operation, PromotePendingMetric):
            raise AppError.invalid("PROMOTION_SETUP_INVALID", "需要单个待绑定指标转正操作")
        setup = tuple(setup)
        ref = operation.ref
        original = self.discover().get(ref)
        if not original or original["file_path"] != operation.ontology_file_path:
            raise AppError.invalid("PENDING_METRIC_NOT_FOUND", ref)
        if any(
            not isinstance(step, (EnsureDataset, EnsureLogicalField, BindConcept)) for step in setup
        ):
            raise AppError.invalid("PROMOTION_SETUP_INVALID", "仅支持数据集、字段与概念绑定")
        blockers = []
        if not upstream_verified(
            self.db, self.view, original.get("depends_on_metrics", []), self.blocked
        ):
            blockers.append("UPSTREAM_PROMOTION_UNVERIFIED")
        candidate = dict(
            meaning,
            unit=operation.unit if "unit" in operation.model_fields_set else original.get("unit"),
            expression=operation.expression.model_dump(exclude_unset=True),
            required_filters=operation.required_filters,
            depends_on_metrics=operation.depends_on_metrics,
        )
        # Supplementary request data cannot establish the proof baseline.
        candidate["metric_variants"] = [
            v.model_dump(exclude_unset=True) for v in operation.metric_variants
        ]
        model = self.files.get(operation.semantic_model_file_path)
        datasets = model.structured_doc["datasets"] if model else []
        dataset = next((d for d in datasets if d["name"] == operation.dataset_name), {})
        table = dataset.get("source")
        fields = {f["name"]: f["expression"]["sql"] for f in dataset.get("fields", [])}
        for step in setup:
            if step.dataset_name != operation.dataset_name or (
                not isinstance(step, BindConcept)
                and step.file_path != operation.semantic_model_file_path
            ):
                raise AppError.invalid("PROMOTION_SETUP_INVALID", "补齐操作须限定在目标数据集")
            if isinstance(step, EnsureDataset):
                table = step.source
                fields.update({f.name: f.expression.sql for f in step.fields})
            elif isinstance(step, EnsureLogicalField):
                fields[step.field_name] = step.column
        entity = operation.dataset_name or operation.semantic_model_file_path
        features = None
        bindings = {}
        if any(isinstance(step, BindConcept) and step.filter_predicate for step in setup):
            blockers.append("BINDING_FILTER_UNVERIFIED")
        if any(
            (isinstance(step, EnsureLogicalField) and step.nonportable_dialects)
            or (
                isinstance(step, EnsureDataset)
                and any(f.expression.nonportable_dialects for f in step.fields)
            )
            for step in setup
        ):
            blockers.append("FIELD_DIALECT_UNVERIFIED")
        if operation.target_scope == "dataset":
            row = self.db.scalar(
                select(ZoneBTableSnapshot).filter_by(
                    project_id=self.pid, batch_id=self.batch.batch_id, table_fqn=table
                )
            )
            published = next(
                (n for n in self.view["graph"] if n["id"] == "table:" + str(table)), None
            )
            if (
                not published
                or "table:" + str(table) in self.blocked
                or (row and row.query_policy != "queryable")
            ):
                blockers.append("SQL_TABLE_QUARANTINED_OR_UNQUERYABLE")
            elif not row or row.b1_sha256 != published["b1_sha256"]:
                blockers.append("B3_TRANSFORM_UNVERIFIED")
            else:
                bundle = published_features(self.db, self.view, {table}).get(table)
                if not bundle or bundle[0].incomplete:
                    blockers.append("B3_TRANSFORM_UNVERIFIED")
                else:
                    features, columns = bundle
                    bindings = {
                        name: f"{table}.{column}"
                        for name, column in fields.items()
                        if column in columns
                    }
                    if len(bindings) != len(fields):
                        blockers.append("B1_BINDING_UNVERIFIED")
                raw = json.loads(row.grain_candidates_json)
                declarations = (
                    {}
                    if raw
                    else load_grain_declarations(
                        self.db,
                        self.pid,
                        self.batch.batch_id,
                        self.view["scope_hash"],
                        [table],
                        actor_user_id=self.uid,
                    )
                )
                if not resolve_grain_proof(
                    self.db,
                    project_id=self.pid,
                    batch_id=self.batch.batch_id,
                    table_fqn=table,
                    scope_hash=self.view["scope_hash"],
                    schema_core_hash=row.schema_core_hash,
                    raw_grain_candidates=raw,
                    declarations=declarations,
                    actor_user_id=self.uid,
                ):
                    blockers.append("SQL_GRAIN_UNVERIFIED")
            expected_bindings = self._reviewed_fields(original, model, dataset)
            names = expression_columns(operation.expression.sql)
            bindings = {name: bindings[name] for name in names if name in bindings}
        else:
            expected_bindings = derived_bindings(
                self.view,
                operation.semantic_model_file_path,
                original.get("depends_on_metrics", []),
            )
            bindings = derived_bindings(
                self.view, operation.semantic_model_file_path, operation.depends_on_metrics
            )
        candidate["bindings"] = bindings
        expected = reviewed_expectations(original, entity, expected_bindings)
        checks = equivalence_checks(expected, candidate, features=features)
        blockers.extend(key for key, c in checks.items() if not c["passed"])
        if blockers:
            return PromotionPlan(ref, original, checks, blockers)
        verified = PromotionEquivalenceChecks.model_validate(
            {
                CHECK_NAMES[key]: dict(status="verified", note=c["detail"])
                for key, c in checks.items()
            }
        )
        op = operation.model_copy(update={"equivalence_checks": verified})
        patch = SemanticPatchCompiler().compile(
            self.files,
            PatchIntent(operations=[*setup, op]),
            pending_history=lambda refs: pending_history(self.db, self.pid, refs),
        )
        if not patch.valid:
            return PromotionPlan(ref, original, checks, [issue.code for issue in patch.issues])
        docs = {p: f.structured_doc for p, f in self.files.items()}
        docs.update({f.file_path: f.structured_doc for f in patch.validation.prepared_files})
        assets = analyze(
            self.db,
            self.project,
            docs,
            self.batch.batch_id,
            include_yaml=False,
            current_tree=False,
            actor_user_id=self.uid,
        )
        if not assets[ref].sql_eligible or self.blocked.intersection(
            patch.footprint.read_set | patch.footprint.write_set
        ):
            return PromotionPlan(
                ref, original, checks, ["PROMOTION_UNVERIFIED", *assets[ref].issues]
            )
        # Keep the compiler's short keys/status for S11 risk evaluation while
        # exposing the named, machine-readable checks to the review UI.
        enriched = {
            ref: {
                CHECK_NAMES[key]: dict(note=c["detail"], name=key, **c) for key, c in checks.items()
            }
        }
        before = {p: f.structured_doc for p, f in self.files.items()}
        diff = build_semantic_diff(
            build_assets(before, include_yaml=False),
            build_assets(docs, include_yaml=False),
            file_hashes={f.file_path: f.content_sha256 for f in patch.validation.prepared_files},
            promotion_checks=enriched,
            promotions=patch.validation.impact_summary["promotions"],
            validation=patch.validation,
            baseline_docs=before,
            candidate_docs=docs,
        )
        patch = replace(patch, promotion_checks=enriched, semantic_diff=diff)
        self.proof_source = dict(
            original={k: v for k, v in original.items() if k != "file_path"},
            bindings=bindings,
            manifest_sha256=self.batch.manifest_sha256,
            batch_id=self.batch.batch_id,
        )
        return PromotionPlan(ref, original, checks, [], patch)

    def register(self, operation, proof, meaning, setup=(), *, request_id):
        """Freeze the plan and its checks in one unapproved revision under the project lock."""
        with self.db.begin_nested():
            return self._register(operation, proof, meaning, setup, request_id)

    def _register(self, operation, proof, meaning, setup, request_id):
        from ...warehouse.publication import lock_project
        from .. import usecases as review
        from .resolution import freeze_diff

        lock_project(self.db, self.pid)
        plan = self.plan(operation, proof, meaning, setup)
        if not plan.ready:
            raise AppError.conflict("PROMOTION_UNVERIFIED", "、".join(plan.blockers))
        authorize_evolution_scope(
            self.db, project_id=self.pid, actor_user_id=self.uid, action="write"
        )
        review.clustering.ensure_current(self.db, self.pid, self.actor)
        validation = plan.patch.validation
        request = review.CreateProposalRequest(
            title="转正 " + plan.original["display_name"],
            summary=f"{plan.ref} · {plan.original['business_formula']}",
            decision_rationale=json.dumps(
                dict(
                    pending=plan.original,
                    proof=self.proof_source,
                    candidate=meaning,
                    checks=plan.equivalence_checks,
                ),
                ensure_ascii=False,
                sort_keys=True,
                allow_nan=False,
            ),
            preview_manifest_sha256=validation.manifest_sha256,
            files=[
                review.FileChangeInput(
                    file_path=f.file_path, operation=f.operation, yaml_content=f.yaml_content
                )
                for f in validation.prepared_files
            ],
        )
        detail = review._register_draft(
            self.db, self.project, self.actor, request, request_id, _utc_now()
        )
        rev = self.db.scalar(
            select(DistillationRevision).filter_by(
                project_id=self.pid, proposal_id=detail.proposal_id, revision=1
            )
        )
        impact = json.loads(rev.impact_summary_json)
        impact["promotion_checks"] = plan.patch.promotion_checks
        freeze_diff(self.db, self.pid, json.loads(rev.files_json), impact)
        # The checks live in the signed semantic facts, not the live overlay comparison.
        for fact in impact["semantic_diff_facts"]["items"]:
            if fact["ref"] == plan.ref and fact["change"] == "promoted":
                fact.update(
                    proof_source_sha256=proof_digest(self.proof_source),
                    candidate_expression_sha256=proof_digest(operation.expression.sql),
                )
        del impact["promotion_checks"]
        rev.impact_summary_json = json.dumps(impact, ensure_ascii=False)
        rev.evidence_sha256 = review._revision_digest(rev, impact)
        proposal = self.db.get(review.DistillationProposal, detail.proposal_id)
        proposal.evidence_fingerprint = review._compute_evidence_fingerprint(
            source=proposal.source,
            evidence_refs=[],
            field_pairs=[],
            manifest_sha256=rev.manifest_sha256,
            evidence_sha256=rev.evidence_sha256,
        )
        if self.db.scalar(
            select(review.DistillationProposal.proposal_id).filter_by(
                project_id=self.pid,
                source=proposal.source,
                evidence_fingerprint=proposal.evidence_fingerprint,
                status="rejected",
            )
        ):
            raise AppError.conflict("DISTILL_DUPLICATE_REJECTED_EVIDENCE", "相同转正证据已驳回")
        self.db.flush()
        return review._build_proposal_detail(self.db, proposal, rev, viewer=self.actor)
