"""Grouped aggregate replay and explicit composition across verified contexts."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import select
from test_sql_variant_integration import _new_run, _publish_release, add_document
from test_sql_variant_integration import sources as sources
from test_sql_variant_integration import warehouse as warehouse
from test_verified_variant_evidence import verified

from semantica_agent.core.errors import AppError
from semantica_agent.modules.distillation import synthesis_draft as draft
from semantica_agent.modules.distillation.evidence_identity import Rule, semantic_fingerprint
from semantica_agent.modules.distillation.evidence_ledger import Evidence
from semantica_agent.modules.distillation.models import DistillationProposal
from semantica_agent.modules.distillation.native_plan import NativePlan
from semantica_agent.modules.documents.models import ZoneADocumentVersion
from semantica_agent.modules.semantics.mapping_types import build_assets

METHOD = "- 类型: `sum`"
SHORT = "- 聚合: `SUM(...)`"
CONCRETE = "- 聚合: `SUM(col_a)`"


@pytest.mark.parametrize("pending", [True, False])
def test_grouped_method_and_ellipsis_survive_route_replay(warehouse, sources, pending):
    gateway = warehouse[1]
    gateway.tables_rows = [
        dict(
            gateway.tables_rows[0],
            table_id=1,
            database_name="db_a",
            table_name="tbl_a",
            column_name=name,
            seq_no=i,
            grain="col_b",
            partition_column_list="col_c",
            data_type="DECIMAL(18,2)" if i == 1 else "VARCHAR",
        )
        for i, name in enumerate(["col_a", "col_b", "col_c"], 1)
    ]
    excerpts = [METHOD, SHORT] if pending else [METHOD, SHORT, CONCRETE]
    text = "\n".join(excerpts) + "\n## 涉及表\n- hive.db_a.tbl_a\n"
    if not pending:
        text += (
            "## 粒度\n- col_b\n## 涉及字段\n| 字段 | 业务名称 |\n|---|---|\n"
            "| col_a | 量甲 |\n| col_c | 量丙 |\n"
        )
    formula = "SUM(col_a)"
    frozen, user, version = _publish_release(warehouse, text, formula)
    with warehouse[2].begin() as db:
        run = _new_run(db, user, "group", frozen, target="指标甲")
        run.phase = "merged"
        add_document(db, run, version, formula, extra=[("definition", s, "rule") for s in excerpts])
        rows = {
            r.rules[0]["rule"]["assertion"]: r
            for r in db.scalars(select(Evidence).filter_by(run_id=run.run_id))
        }
        for source in excerpts:
            rows[source].rules = [
                dict(rows[SHORT].rules[0], mention_ids=rows[source].rules[0]["mention_ids"])
            ]
        db.flush()
        # Materialization builds the native plan and records each original route.
        draft.materialize(db, run, settings=warehouse[0].app.state.settings, user_id=user)
        assert run.proposal_id, run.blocker
        proposal = db.get(DistillationProposal, run.proposal_id)
        assert rows[formula].rules[0]["destination"] == ("pending_metrics" if pending else "metric")
        draft.check_routes(db, proposal, [run])
        doc = db.get(ZoneADocumentVersion, version)
        original = doc.normalized_text
        doc.normalized_text = original.replace(METHOD, "- 类型: `avg`")
        db.flush()
        with pytest.raises(AppError):
            draft.check_routes(db, proposal, [run])
        doc.normalized_text = original
        db.flush()
        row = rows[METHOD]
        route, anchor = row.rules[0], row.anchor
        for change in (
            {"status": "PENDING"},
            {"target_ref": "other"},
            {"fingerprint": "stale"},
            {"shorthand_identity": "stale"},
            {"aggregate_manifest": None},
        ):
            row.rules = [dict(route, **change)]
            with pytest.raises(AppError):
                draft.check_routes(db, proposal, [run])
        row.rules = [route]
        for field in ("doc_id", "version_id", "project_id"):
            row.anchor = dict(anchor, **{field: "other"})
            with pytest.raises(AppError):
                draft.check_routes(db, proposal, [run])
        row.anchor = anchor
        row.status = "PENDING"
        db.flush()
        with pytest.raises(AppError):
            draft.check_routes(db, proposal, [run])
        row.status = "MERGED"
        row.rules = [{k: v for k, v in route.items() if k != "status"}]
        db.flush()
        draft.check_routes(db, proposal, [run])
        row.rules = []
        db.flush()
        with pytest.raises(AppError):
            draft.check_routes(db, proposal, [run])
        row.rules = [route]
        for survivor in rows.values():
            survivor.rules = [
                {k: v for k, v in link.items() if k != "aggregate_manifest"}
                for link in survivor.rules
            ]
        db.flush()
        with pytest.raises(AppError):
            draft.check_routes(db, proposal, [run])
        row.rules = []
        db.flush()
        with pytest.raises(AppError):
            draft.check_routes(db, proposal, [run])
        # Omit rows from the merged query too, so no empty link list signals the loss.
        for source in excerpts:
            rows[source].rules = []
            rows[source].status = "PENDING"
        db.flush()
        with pytest.raises(AppError):
            draft.check_routes(db, proposal, [run])
        for source in excerpts:
            rows[source].status = "MERGED"
            rows[source].rules = []
        db.flush()
        with pytest.raises(AppError):
            draft.check_routes(db, proposal, [run])


def statement(target, *, formula=None, **changes):
    return Rule(
        target=target,
        business_domain="域甲",
        object=target,
        applicable_scope=f"范围{target}",
        effective_from=None,
        effective_to=None,
        statement_type="formula" if formula else "definition",
        formula=formula,
        assertion=formula or f"{target}是甲的组成部分",
        grain="不适用",
        precision="不适用",
        unit="不适用",
        conditions=[],
        exceptions=[],
    ).model_copy(update=changes)


def composite_plan(baseline=None):
    parent = statement("甲", formula="甲 = ${乙} + ${丙}")
    parts = [statement("乙"), statement("丙")]
    rules = [parent, *parts]
    targets = {r.target for r in rules}
    assert not draft._formula_dependencies(rules, targets, {})
    claims = []
    for line, rule in enumerate(rules, 1):
        claim = verified(
            rule.statement_type,
            rule.assertion,
            line,
            target=rule.target,
            business_domain=rule.business_domain,
            object=rule.object,
            applicable_scope=rule.applicable_scope,
            unit=rule.unit,
        )
        assert claim.statement == rule
        claims.append(claim)
    text = "\n".join(r.assertion for r in rules)
    plan = NativePlan(baseline or {}, claims, True, document_texts={("a", "v1"): text})
    plan.build()
    assets = build_assets(plan.docs, include_yaml=False)
    refs = {semantic_fingerprint(c.statement): {c.ref} for c in claims}
    assert claims[0].destination == "pending_metrics"
    assert not plan.sql_variant_refs
    return rules, targets, claims, assets, refs


def test_explicit_component_relationship_resolves_distinct_objects():
    rules, targets, claims, assets, refs = composite_plan()
    parent = rules[0]
    assert not assets[claims[0].ref].payload.get("depends_on_metrics")

    def failures():
        return draft._formula_dependencies(
            rules, targets, {}, reviewed_assets=assets, routed_refs=refs
        )

    assert not failures()
    parent_key = semantic_fingerprint(parent)
    parent_refs = refs.pop(parent_key)
    assert failures() == {"甲"}
    refs[parent_key] = parent_refs
    original = assets.pop(claims[1].ref)
    assets[original.ref] = original.model_copy(update={"kind": "metric"})
    assert failures() == {"甲"}
    del assets[original.ref]
    replacement = original.model_copy(update={"ref": original.ref + "_other"})
    assets[replacement.ref] = replacement
    assert failures() == {"甲"}


@pytest.mark.parametrize("change", ["rival", "renamed", "duplicate_parent", "scope"])
def test_composite_requires_unique_reviewed_identities(change):
    rules, targets, claims, assets, refs = composite_plan()
    parent = assets[claims[0].ref]
    if change == "renamed":
        parent.payload["display_name"] = "丁"
        assets[parent.ref] = parent.model_copy(update={"name": "丁"})
    elif change == "scope":
        parent.payload["scope"] = draft._scope(rules[1])
    else:
        original = assets[claims[1].ref] if change == "rival" else parent
        other = original.ref + "_other"
        assets[other] = original.model_copy(update={"ref": other})
        if change == "duplicate_parent":
            refs[semantic_fingerprint(rules[0])].add(other)
    assert draft._formula_dependencies(
        rules, targets, {}, reviewed_assets=assets, routed_refs=refs
    ) == {"甲"}


def test_definition_cannot_supply_unrelated_baseline_metric_edge():
    other = verified(
        "formula",
        "乙 = 1 + 2",
        target="乙",
        business_domain="域甲",
        object="丁",
        applicable_scope="范围丁",
    )
    seed = verified("definition", "丁的说明", 2, target="丁", business_domain="域甲", object="丁")
    text = other.statement.assertion + "\n" + seed.statement.assertion
    baseline = NativePlan({}, [other, seed], True, document_texts={("a", "v1"): text})
    baseline.build()
    assert other.destination == "pending_metrics"
    rules, targets, claims, assets, refs = composite_plan(baseline.docs)
    assert assets[claims[0].ref].payload["depends_on_metrics"] == [other.ref]
    assert draft._formula_dependencies(
        rules, targets, baseline.docs, reviewed_assets=assets, routed_refs=refs
    ) == {"甲"}


@pytest.mark.parametrize("change", ["unsigned", "destination", "reuse", "status"])
def test_component_route_requires_signed_compatible_definition(monkeypatch, change):
    _, targets, claims, assets, _ = composite_plan()
    rows, anchors = [], []
    for claim in claims:
        row = claim.sources[0]
        row.status = "MERGED"
        row.rules[0].update(
            rule=claim.statement.model_dump(),
            status="MERGED",
            destination=claim.destination,
            target_ref=claim.ref,
            asset_identity=draft.asset_identity(assets[claim.ref]),
        )
        rows.append(row)
        anchors.append(dict(row.anchor, source_type="zone_a", target_ref=claim.ref))
    revision = SimpleNamespace(evidence_items_json=json.dumps(anchors), evidence_refs_json="[]")
    proposal = SimpleNamespace(project_id="demo", proposal_id="p", current_revision=1)
    db = Mock()
    db.scalar.return_value = revision
    db.scalars.return_value = rows
    for name, result in {
        "_load_baseline_file_records": {},
        "verify_review_evidence": {},
        "publication_closed": True,
        "reviewed_files": ([],),
        "build_assets": assets,
        "_task_targets": targets,
    }.items():
        monkeypatch.setattr(draft, name, Mock(return_value=result))
    draft.check_routes(db, proposal, [])
    if change in ("unsigned", "reuse"):
        anchors.pop(1)
        revision.evidence_items_json = json.dumps(anchors)
    if change == "destination":
        rows[1].rules[0]["destination"] = "pending_metrics"
    elif change == "reuse":
        rows[1].rules[0]["destination"] = "reuse"
    elif change == "status":
        rows[1].status = "PENDING"
    with pytest.raises(AppError):
        draft.check_routes(db, proposal, [])


@pytest.mark.parametrize("scope", ["甲的组成部分", "甲的组成"])
def test_negative_assertion_overrides_component_scope(scope):
    rules = [
        statement("甲", formula="甲 = 乙 + 丙", applicable_scope=scope),
        statement("乙", assertion="乙不是甲的组成部分", applicable_scope=scope),
        statement("丙"),
    ]
    assert draft._formula_dependencies(rules, {"甲", "乙", "丙"}, {}) == {"甲"}


@pytest.mark.parametrize(
    "change",
    [
        {"assertion": "乙与甲相关"},
        {"assertion": "乙不是甲的组成部分"},
        {"assertion": "乙是丙甲的组成部分"},
        {"business_domain": "域乙"},
        {"effective_from": "2030-01-01"},
        {"effective_to": "2030-01-01"},
        {"conditions": ["条件甲"]},
        {"exceptions": ["条件乙"]},
        {"grain": "粒度乙"},
    ],
)
def test_name_alone_or_incompatible_component_blocks(change):
    rules = [statement("甲", formula="甲 = 乙 + 丙"), statement("乙", **change), statement("丙")]
    assert draft._formula_dependencies(rules, {"甲", "乙", "丙"}, {}) == {"甲"}


def test_shared_composition_scope_requires_a_composite_and_explicit_context():
    targets = {"甲", "乙", "丙"}
    for scope, expected in [("甲的组成", set()), ("范围甲", {"甲"})]:
        parent = statement("甲", formula="甲 = 乙 + 丙", applicable_scope=scope)
        parts = [statement(name, applicable_scope=scope, assertion=name) for name in ("乙", "丙")]
        assert draft._formula_dependencies([parent, *parts], targets, {}) == expected
    single = statement("甲", formula="甲 = 乙 + 1")
    assert draft._formula_dependencies([single, statement("乙")], targets, {}) == {"甲"}


def test_reserved_missing_ambiguous_and_cyclic_components_block_transitive_consumers():
    rules = [
        statement("甲", formula="甲 = 乙 + 丙"),
        statement("丙"),
        statement("丁", formula="丁 = ${甲} + 1", object="甲", applicable_scope="范围甲"),
    ]
    targets = {"甲", "乙", "丙", "丁"}
    assert not draft._formula_dependencies([*rules, statement("乙")], targets, {})
    assert draft._formula_dependencies(rules, targets, {}) == {"甲", "丁"}
    rivals = [statement("乙"), statement("乙", object="其他")]
    assert draft._formula_dependencies([*rules, *rivals], targets, {}) == {"甲", "丁"}
    cycle = statement("乙", formula="乙 = ${甲} + 1", object="甲", applicable_scope="范围甲")
    assert draft._formula_dependencies([*rules, cycle], targets, {}) == {"甲", "乙", "丁"}


@pytest.mark.parametrize("operand", ["col_b", "col_a"])
def test_concrete_operand_must_match_even_with_abbreviated_representative(operand):
    formula = f"SUM({operand})"
    excerpts = [METHOD, SHORT, CONCRETE]
    if operand == "col_a":
        excerpts.append(CONCRETE.replace("col_a", "col_b"))
    owner = verified("formula", formula, 1, target="甲", object="甲")
    peers = [
        verified("definition", SHORT, i, raw=s, target="甲", object="甲")
        for i, s in enumerate(excerpts, 2)
    ]
    peer = peers[0]
    peer.sources = [p.sources[0] for p in peers]
    text = "\n".join([formula, *excerpts])
    plan = NativePlan({}, [owner, peer], True, document_texts={("a", "v1"): text})
    plan.build()
    assert peer.destination == "review_blocker"
    assert "AGGREGATE_OWNER_UNPROVEN" in peer.diagnostics
