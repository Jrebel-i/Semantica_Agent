"""Frozen disclosure, complete composition proofs and physical isolation."""

import pytest
from sqlalchemy import select
from test_sql_variant_integration import _new_run, _publish_release, add_document
from test_sql_variant_integration import sources as sources
from test_sql_variant_integration import warehouse as warehouse
from test_wave7i_cross_target_deps import TOTAL, failures, item, native_base
from test_wave20e_draft_and_composite import composite_plan, statement

from semantica_agent.core.errors import AppError
from semantica_agent.modules.distillation import synthesis_draft as draft
from semantica_agent.modules.distillation import synthesis_router as router
from semantica_agent.modules.distillation.evidence_identity import semantic_fingerprint
from semantica_agent.modules.distillation.public_projection import project_public_prose
from semantica_agent.modules.distillation.synthesis_records import BatchRecord, digest


def release(warehouse, *rules, header=""):
    gateway = warehouse[1]
    gateway.tables_rows = [
        dict(
            gateway.tables_rows[0],
            table_id=1,
            database_name="db_a",
            table_name="tbl_a",
            column_name=name,
            seq_no=i,
            grain="col_k",
            partition_column_list="col_p",
            data_type="TIMESTAMP" if i == 1 else "VARCHAR",
        )
        for i, name in enumerate(["col_t", "col_b", "col_k", "col_p", "token"], 1)
    ]
    gateway.tables_rows.extend(
        dict(
            gateway.tables_rows[0],
            table_id=2,
            table_name="tbl_other",
            column_name=name,
            seq_no=i,
            grain="id",
            partition_column_list="status",
            data_type="VARCHAR",
        )
        for i, name in enumerate(["id", "domain", "status", "col_metric_val"], 1)
    )
    text = header + "\n".join(r.assertion for r in rules[1:])
    return _publish_release(warehouse, text, rules[0].assertion)


def merged(db, context, task, rule, column=None):
    frozen, user, version = context
    run = _new_run(db, user, task, frozen, target=rule.target)
    run.phase = "merged"
    add_document(db, run, version, rule.assertion, formula_only=True)
    row = db.scalar(select(draft.Evidence).filter_by(run_id=run.run_id))
    row.rules = [
        dict(
            row.rules[0],
            rule=rule.model_dump(),
            fingerprint=semantic_fingerprint(rule),
            destination="metric_candidate" if rule.formula else "rule",
        )
    ]
    if column:
        row.mentions = [
            dict(
                row.mentions[0],
                physical_candidates=[
                    dict(proposed_table_ref="hive.db_a.tbl_a", proposed_column=column)
                ],
            )
        ]
    db.flush()
    return run


def plan(warehouse, db, run):
    draft.materialize(db, run, settings=warehouse[0].app.state.settings, user_id=run.user_id)
    db.flush()


@pytest.mark.parametrize("identifier", ["`col_t`", "col_metric_val", "`field_x`"])
def test_disclosure_is_independent_of_peer_eligibility(warehouse, sources, identifier):
    rule = statement("甲", assertion=f"甲不包含 {identifier}。")
    peer = statement("乙", formula="SUM(col_t)")
    context = release(warehouse, rule, peer)
    with warehouse[2].begin() as db:
        for task in ("alone", "together", "quarantined", "retry"):
            run = merged(db, context, task, rule)
            if task in ("together", "quarantined"):
                sibling = merged(db, context, task, peer)
                if task == "quarantined":
                    row = db.scalar(select(draft.Evidence).filter_by(run_id=sibling.run_id))
                    row.status, row.rules = "QUARANTINED", []
                    sibling.phase = "blocked"
                    previous = run.run_id
            if task == "retry":
                run.previous_id = previous
            plan(warehouse, db, run)
            assert run.blocker_code == "BUSINESS_RULE_UNSUPPORTED", (task, run.blocker)
            assert not run.proposal_id


@pytest.mark.parametrize("name", ["".join(map(chr, range(65, 68))), "Alpha"])
def test_unrestricted_inline_business_words_survive(name):
    text = f"甲包含 `{name}`。"
    assert project_public_prose(text, source_text=text, strict_sql=False).text == text


def test_catalog_words_and_retained_sibling_survive_retry(warehouse, sources, monkeypatch):
    rule = statement("甲", formula="甲 = 乙 + 1")
    peer = statement("丙", formula="SUM(auxiliary)")
    prose = statement("丁", assertion="丁表示 ID 和 domain 的状态。")
    context = release(warehouse, rule, peer, prose)
    with warehouse[2].begin() as db:
        original = merged(db, context, "original", rule)
        sibling = merged(db, context, "original", peer)
        row = db.scalar(select(draft.Evidence).filter_by(run_id=sibling.run_id))
        for run in (original, merged(db, context, "retry", rule)):
            if run != original:
                run.previous_id = original.run_id
                db.flush()
            assert "auxiliary" in router._run_restricted(db, [run.run_id])
            row.status, sibling.phase = "QUARANTINED", "blocked"
            db.flush()
            assert "auxiliary" in router._run_restricted(db, [run.run_id])
        merged_prose = merged(db, context, "retry", prose)
        plan(warehouse, db, run)
        assert run.proposal_id and merged_prose.proposal_id == run.proposal_id
        proposal = db.get(draft.DistillationProposal, run.proposal_id)
        runs = [run, merged_prose]
        draft.check_routes(db, proposal, runs)
        restricted = router._run_restricted(db, router._planning_run_ids(db, run))
        assert {"auxiliary", "col_metric_val"} <= restricted
        assert not {"id", "domain", "status"} & restricted
        assert "auxiliary" not in router._safe_conflict_quote(
            {"assertion": "请检查 auxiliary"}, restricted
        )
        load = draft.load_zone_c

        def edited(path, text):
            doc = load(path, text)
            for entry in doc.get("annotations", {}).get("semantica", {}).get("pending_metrics", []):
                entry["pending_reason"] = "请核实 auxiliary"
            return doc

        monkeypatch.setattr(draft, "load_zone_c", edited)
        with pytest.raises(AppError):
            draft.check_routes(db, proposal, runs)


def test_verified_batch_and_retained_attempt_classify_arithmetic(warehouse, sources):
    rule = statement("Z", formula="Z = (A + B) * 0.5")
    context = release(warehouse, rule)
    with warehouse[2].begin() as db:
        run = merged(db, context, "batch", rule)
        result = dict(
            core_definitions=[],
            filters_and_exclusions=[],
            exceptions_and_boundaries=[],
            intra_batch_conflicts=[],
            unresolved_subterms=[],
            source_coverage=[dict(source_id="s", rule_ids=["r", "r2"])],
            formulas_and_grains=[
                dict(id="r", source_id="s", quote=rule.assertion, rule=rule.model_dump()),
                dict(
                    id="r2",
                    source_id="s",
                    quote="Y = C + D + E + F",
                    rule=statement("Y", formula="Y = C + D + E + F").model_dump(),
                ),
            ],
        )
        db.add(
            BatchRecord(
                run_id=run.run_id,
                stage="extract",
                ordinal=1,
                inputs=[],
                digest=digest(result),
                state="verified",
                result=result,
                checksum=digest(result),
                attempts=[
                    dict(restricted_identifiers=["F"]),
                    dict(restricted_identifiers=["A", "B", "C", "D", "E", "F", "retained"]),
                ],
            )
        )
        db.flush()
        restricted = router._run_restricted(db, [run.run_id])
        assert {"retained", "F"} <= restricted
        assert not {"A", "B", "C", "D", "E"} & restricted
        row = db.scalar(select(draft.Evidence).filter_by(run_id=run.run_id))
        row.mentions = [
            dict(
                physical_candidates=[
                    dict(proposed_column="A", proposed_table_ref="hive.db_a.tbl_a")
                ]
            )
        ]
        db.flush()
        assert {"A", "token"} <= router._run_restricted(db, [run.run_id])


def test_quarantine_redacts_embedded_identifiers(warehouse, sources):
    rule = statement("甲 token", assertion="甲表示属性。")
    context = release(warehouse, rule)
    with warehouse[2].begin() as db:
        run = merged(db, context, "hidden", rule)
        row = db.scalar(select(draft.Evidence).filter_by(run_id=run.run_id))
        row.status, row.reason = "QUARANTINED", "请核实 token"
        db.flush()
        for label, expected in [("业务名称", "业务名称"), ("业务 token", "待核实业务名称")]:
            [entry] = draft.quarantined_items(
                db, [run], restricted={"token"}, public_labels={rule.target: label}
            )
            assert entry["target_ref"] == expected
            assert "token" not in entry["description"]


PARENT = statement("甲", formula="甲 = 乙 + 丙 + 丁 + 戊")
PARTS = [statement(name) for name in "乙丙丁戊"]


def test_bare_equation_requires_all_four_routes_at_planning_and_approval(
    warehouse, sources, monkeypatch
):
    context = release(warehouse, PARENT, *PARTS)
    with warehouse[2].begin() as db:
        for count in range(5):
            runs = [merged(db, context, str(count), r) for r in [PARENT, *PARTS[:count]]]
            parent = runs[0]
            plan(warehouse, db, parent)
            if count < 4:
                assert parent.blocker_code == "UNRESOLVED_REFERENCE", count
                assert not parent.proposal_id
        assert parent.proposal_id, parent.blocker
        proposal = db.get(draft.DistillationProposal, parent.proposal_id)
        draft.check_routes(db, proposal, runs)
        build = draft.build_assets

        def with_rival(*args, **kwargs):
            assets = build(*args, **kwargs)
            original = next(asset for asset in assets.values() if asset.name == "乙")
            rival = statement("乙", effective_from="2026-06-01", effective_to="2026-06-30")
            ref = original.ref + "_other"
            assets[ref] = original.model_copy(
                update={
                    "ref": ref,
                    "payload": dict(
                        original.payload,
                        scope=draft._scope(rival),
                        effective_from=rival.effective_from,
                        effective_to=rival.effective_to,
                        ref=ref,
                    ),
                }
            )
            return assets

        with monkeypatch.context() as patch:
            patch.setattr(draft, "build_assets", with_rival)
            with pytest.raises(AppError):
                draft.check_routes(db, proposal, runs)
        for removed in reversed(runs[1:]):
            removed.task_id = "outside"
            db.flush()
            runs.pop()
            with pytest.raises(AppError) as error:
                draft.check_routes(db, proposal, runs)
            assert error.value.code == "SYNTHESIS_UNRESOLVED"


@pytest.mark.parametrize(
    "role",
    [
        "乙的业务角色是角色一，己不是甲的组成部分",
        "乙的业务角色是角色一，乙不是甲乙的组成部分",
        "乙的业务角色是角色一",
        "| 乙 | 业务角色：角色一 |",
        "| 乙 | 角色一 |",
    ],
)
def test_verified_roles_in_equation_document(warehouse, sources, role):
    rules = [PARENT, statement("乙", assertion=role), *PARTS[1:]]
    header = "| 组件 | 业务角色 |\n| --- | --- |\n" if role == "| 乙 | 角色一 |" else ""
    context = release(warehouse, *rules, header=header)
    with warehouse[2].begin() as db:
        runs = [merged(db, context, "roles", rule) for rule in rules]
        plan(warehouse, db, runs[0])
        assert runs[0].proposal_id, [r.blocker for r in runs]
        proposal = db.get(draft.DistillationProposal, runs[0].proposal_id)
        draft.check_routes(db, proposal, runs)
        document = db.get(draft.ZoneADocumentVersion, context[2])
        document.normalized_text = document.normalized_text.replace(role, "其他说明")
        db.flush()
        with pytest.raises(AppError):
            draft.check_routes(db, proposal, runs)


@pytest.mark.parametrize("failure", ["negative", "rival"])
def test_component_proof_rejects_contradictions_and_active_rivals(warehouse, sources, failure):
    role = "乙的业务角色是角色一"
    if failure == "negative":
        role += "，乙不是甲的组成部分"
    rules = [PARENT, statement("乙", assertion=role), *PARTS[1:]]
    if failure == "rival":
        rules.append(statement("乙", assertion="乙的业务角色是角色二"))
    context = release(warehouse, *rules)
    with warehouse[2].begin() as db:
        runs = [merged(db, context, "roles", rule) for rule in rules]
        plan(warehouse, db, runs[0])
        assert runs[0].blocker_code == "UNRESOLVED_REFERENCE"


def test_physical_type_mismatch_isolated_before_routing(warehouse, sources, monkeypatch):
    rules = [statement(n, assertion=f"{n}表示属性{n}。") for n in "甲乙"]
    context = release(warehouse, *rules)
    # Simulate a legacy catalog without B1 type inference so physical.analyze() rejects col_t.
    monkeypatch.setattr(draft.NativePlan, "_apply_mapping_types", lambda self, mappings: None)
    with warehouse[2].begin() as db:
        bad = merged(db, context, "batch", rules[0], "col_t")
        good = merged(db, context, "batch", rules[1], "col_b")
        plan(warehouse, db, bad)
        assert bad.blocker_code == "PHYSICAL_INELIGIBLE" and not bad.proposal_id
        assert "B1" in bad.blocker and "col_t" not in bad.blocker
        assert good.proposal_id and not good.blocker
        assert (
            not db.scalar(select(draft.Evidence).filter_by(run_id=bad.run_id))
            .rules[0]
            .get("target_ref")
        )
        link = db.scalar(select(draft.Evidence).filter_by(run_id=good.run_id)).rules[0]
        assert link["mapping_refs"]
        draft.check_routes(db, db.get(draft.DistillationProposal, good.proposal_id), [good])


@pytest.mark.parametrize(
    "text", ["甲 = 乙 * 1.25", "甲 = 乙 + 1e3", "使用 `col_a` 汇总", "SUM(col_a)"]
)
def test_single_variable_or_sql_is_not_a_composite(text):
    assert not draft._formula_dependencies([statement("甲", formula=text)], {"甲"}, {})


def test_ascii_equation_and_business_words_remain_public(warehouse, sources):
    rules = [statement("A", formula="A = B + C + D + E")]
    rules.extend(statement(name, assertion=f"{name}是A的组成部分") for name in "BCDE")
    context = release(warehouse, *rules)
    with warehouse[2].begin() as db:
        runs = [merged(db, context, "ascii", rule) for rule in rules]
        plan(warehouse, db, runs[0])
        assert runs[0].proposal_id, [r.blocker for r in runs]
        draft.check_routes(db, db.get(draft.DistillationProposal, runs[0].proposal_id), runs)


@pytest.mark.parametrize(
    "formula", ["乙、丙、丁、戊 四项汇总", "乙、丙、丁、IN", "乙、丙、丁、戊 未知说明"]
)
def test_incomplete_enumeration_blocks_planning_and_approval(
    warehouse, sources, monkeypatch, formula
):
    rules = [statement("甲", formula=formula), *PARTS[:3]]
    context = release(warehouse, *rules)
    with warehouse[2].begin() as db:
        runs = [merged(db, context, "missing", rule) for rule in rules]
        plan(warehouse, db, runs[0])
        assert runs[0].blocker_code == "UNRESOLVED_REFERENCE"
        # Simulate a proposal made before dependency validation was introduced.
        legacy = [merged(db, context, "legacy", rule) for rule in rules]
        with monkeypatch.context() as patch:
            patch.setattr(draft, "_formula_dependencies", lambda *args, **kwargs: set())
            plan(warehouse, db, legacy[0])
        assert legacy[0].proposal_id, legacy[0].blocker
        proposal = db.get(draft.DistillationProposal, legacy[0].proposal_id)
        with pytest.raises(AppError):
            draft.check_routes(db, proposal, legacy)


@pytest.mark.parametrize("expression", ["Base = X / Y", "Base = X + Y"])
def test_published_arithmetic_does_not_require_unverified_components(expression, monkeypatch):
    baseline, entry = native_base("formula", expression)
    entry.update(statement_type="formula", conditions=[], exceptions=[])
    assert not failures(item("formula", TOTAL, 1, "Total").statement, docs=baseline.docs)
    base_rule = item("formula", expression, 1, "Base").statement
    verified_map = {
        ref: {semantic_fingerprint(base_rule): base_rule}
        for ref, asset in draft.build_assets(baseline.docs, include_yaml=False).items()
        if asset.kind in ("metric", "pending_metric") and asset.name == "Base"
    }
    assert verified_map
    monkeypatch.setattr(draft, "_approved_rules", lambda *args, **kwargs: verified_map)
    assert not draft._formula_dependencies(
        [item("formula", TOTAL, 1, "Total").statement],
        {},
        baseline.docs,
        db=object(),
        project_id="p",
    )


@pytest.mark.parametrize(
    "negative", ["乙不再属于甲的组成部分", "乙不是甲的组成部分", "乙并不是甲的组成部分"]
)
def test_full_role_row_rejects_contradiction(warehouse, sources, negative):
    table = negative.startswith(("乙不是", "乙并不是"))
    role = "业务角色：角色一" if table else f"乙的业务角色是角色一，{negative}"
    excerpt = f"| 乙 | {role} | {negative} |" if table else role
    rules = [PARENT, statement("乙", assertion=excerpt), *PARTS[1:]]
    context = release(warehouse, *rules)
    with warehouse[2].begin() as db:
        runs = [merged(db, context, "roles", rule) for rule in rules]
        if table:
            row = db.scalar(select(draft.Evidence).filter_by(run_id=runs[1].run_id))
            cell = statement("乙", assertion=role)
            row.rules = [
                dict(row.rules[0], rule=cell.model_dump(), fingerprint=semantic_fingerprint(cell))
            ]
            db.flush()
        plan(warehouse, db, runs[0])
        assert runs[0].blocker_code == "UNRESOLVED_REFERENCE"


@pytest.mark.parametrize("assertion", ["乙不是甲的组成部分", "乙是甲的组成部分"])
def test_partial_period_rivals_block_planning_and_review(assertion):
    rules, targets, claims, assets, refs = composite_plan()
    rival = statement(
        "乙", assertion=assertion, effective_from="2026-06-01", effective_to="2026-06-30"
    )
    assert draft._formula_dependencies([*rules, rival], targets, {}) == {"甲"}
    original = assets[claims[1].ref]
    ref = original.ref + "_other"
    assets[ref] = original.model_copy(
        update={"ref": ref, "payload": dict(original.payload, scope=draft._scope(rival))}
    )
    assert draft._formula_dependencies(
        rules, targets, {}, reviewed_assets=assets, routed_refs=refs
    ) == {"甲"}


@pytest.mark.parametrize("ambiguous", [False, True])
def test_physical_failure_follows_transitive_dependents_before_writing(
    warehouse, sources, monkeypatch, ambiguous
):
    rules = [statement(n, assertion=f"{n}表示属性{n}。") for n in "甲乙丙丁"]
    context = release(warehouse, *rules)
    build, analyze = draft.NativePlan.build, draft.analyze
    refs = {}

    def with_owners(native):
        changes = build(native)
        claims = {claim.statement.target: claim for claim in native.claims}
        refs.clear()
        if "甲" in claims:
            refs.update({name: claim.ref for name, claim in claims.items()})
            refs["甲"] = claims["甲"].mapping_refs[0]
            if ambiguous:
                claims["丁"].mapping_refs.append(refs["甲"])
        return changes

    def with_dependencies(*args, **kwargs):
        assets = analyze(*args, **kwargs)
        if refs:
            assets[refs["甲"]].reverse_refs.append(refs["乙"])
            assets[refs["乙"]].reverse_refs.append(refs["丙"])
        return assets

    monkeypatch.setattr(draft.NativePlan, "build", with_owners)
    monkeypatch.setattr(draft.NativePlan, "_apply_mapping_types", lambda self, mappings: None)
    monkeypatch.setattr(draft, "analyze", with_dependencies)
    with warehouse[2].begin() as db:
        runs = [
            merged(db, context, "chain", rule, column)
            for rule, column in zip(rules, ["col_t", None, None, "col_b"], strict=True)
        ]
        if ambiguous:
            with pytest.raises(AppError) as error:
                plan(warehouse, db, runs[0])
            assert error.value.code == "SYNTHESIS_UNRESOLVED"
            assert all(not run.blocker and not run.proposal_id for run in runs)
        else:
            plan(warehouse, db, runs[0])
            assert all(
                run.blocker_code == "PHYSICAL_INELIGIBLE" and not run.proposal_id
                for run in runs[:3]
            )
            assert runs[-1].proposal_id and not runs[-1].blocker
            draft.check_routes(
                db, db.get(draft.DistillationProposal, runs[-1].proposal_id), [runs[-1]]
            )


def test_complete_summaries_preserve_all_names_and_reject_ambiguous_counts():
    for last, suffix in [("戊", " 四项汇总"), ("IN", "")]:
        parent = statement("甲", formula=f"乙、丙、丁、{last}{suffix}")
        rules = [parent, *PARTS[:3], statement(last)]
        assert not draft._formula_dependencies(rules, {r.target for r in rules}, {})
    incomplete = statement("甲", formula="乙、丙、丁 四项汇总")
    assert draft._formula_dependencies([incomplete, *PARTS], set("甲乙丙丁戊"), {}) == {"甲"}
    prose = statement("甲", formula="按月统计，按年汇总")
    assert not draft._formula_dependencies([prose], {"甲"}, {})


def test_grounded_symbolic_list_requires_all_components():
    parent = statement("甲", formula="乙、丙、丁、戊")
    assert draft._formula_dependencies([parent, *PARTS[:2]], {"甲", "乙", "丙"}, {}) == {"甲"}
    assert not draft._formula_dependencies([parent, *PARTS], set("甲乙丙丁戊"), {})


def test_active_contradiction_cannot_be_hidden_by_a_positive_component():
    negative = statement("乙", assertion="乙不属于甲的组成部分")
    assert draft._formula_dependencies([PARENT, *PARTS, negative], set("甲乙丙丁戊"), {}) == {"甲"}


def test_no_surviving_physical_target_creates_no_proposal(warehouse, sources, monkeypatch):
    rule = statement("甲", assertion="甲表示属性甲。")
    context = release(warehouse, rule)
    monkeypatch.setattr(draft.NativePlan, "_apply_mapping_types", lambda self, mappings: None)
    with warehouse[2].begin() as db:
        run = merged(db, context, "batch", rule, "col_t")
        plan(warehouse, db, run)
        assert run.blocker_code == "PHYSICAL_INELIGIBLE" and not run.proposal_id


def test_unknown_physical_owner_aborts(warehouse, sources, monkeypatch):
    rule = statement("甲", assertion="甲表示属性甲。")
    context = release(warehouse, rule)
    build = draft.NativePlan.build

    def orphan(plan):
        changes = build(plan)
        plan.physical.add("binding:unknown")
        return changes

    monkeypatch.setattr(draft.NativePlan, "build", orphan)
    with warehouse[2].begin() as db:
        run = merged(db, context, "batch", rule, "col_b")
        with pytest.raises(AppError) as error:
            plan(warehouse, db, run)
        assert error.value.code == "SYNTHESIS_UNRESOLVED"
        assert not run.proposal_id
