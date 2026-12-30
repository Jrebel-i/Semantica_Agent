"""Verified document mappings through the native plan and pinned Ossie validators."""

from types import SimpleNamespace

import pytest
import yaml
from native_adp_helpers import MAPPING, MODEL, ONTOLOGY, native_files
from test_cross_doc_migration import sources as sources
from test_cross_doc_migration import warehouse as warehouse

from semantica_agent.modules.distillation.evidence_identity import Rule
from semantica_agent.modules.distillation.migration_mappings import (
    MappingAmbiguous,
    MappingUnproven,
    bind_definition,
)
from semantica_agent.modules.distillation.native_plan import Claim, NativePlan, PlanBlocker
from semantica_agent.modules.distillation.sql_variant_admission import PinnedZoneBCatalog
from semantica_agent.modules.semantics.native import validate_tree

TABLE = "hive.air_dw.eligible_orders"
CANDIDATE = dict(proposed_table_ref=TABLE, proposed_column="client_os")


def documents():
    return {f["file_path"]: yaml.safe_load(f["yaml_content"]) for f in native_files()}


def definition(*candidates, text="订单终端指下单时使用的终端。", **updates):
    rule = Rule(
        statement_type="definition",
        target="订单终端",
        assertion=text,
        business_domain="机票",
        applicable_scope="订单",
        object="订单",
        unit="不适用",
        precision="不适用",
        grain="不适用",
        effective_from=None,
        effective_to=None,
        formula=None,
        conditions=[],
        exceptions=[],
    ).model_copy(update=updates)
    return Claim(rule, mapping_evidence=list(candidates))


def plan_for(claim, docs=None, *, grain=("order_no",), source=None):
    catalog = PinnedZoneBCatalog.from_tables(
        [
            dict(
                table_fqn=TABLE,
                columns=["order_no", "paid_cny", "client_os"],
                grain_candidates=list(grain),
            )
        ],
        b_snapshot_ref="frozen",
    )
    plan = NativePlan(docs or {}, [claim], True, zone_b_catalog=catalog)
    if source:
        claim.sources.append(
            SimpleNamespace(anchor=dict(doc_id="doc", version_id="v", start_line=1, end_line=1))
        )
        plan.document_texts["doc", "v"] = source
    return plan


def binding(plan, claim):
    assert not list(validate_tree(plan.docs, "warehouse"))
    (mapping,) = [doc for path, doc in plan.docs.items() if path.startswith("mappings/")]
    bindings = mapping["nonportable_extensions"][0]["data"]["bindings"]
    (ref,) = claim.mapping_refs
    assert ref in plan.physical
    return next(b for b in bindings if b["ref"] == ref)


@pytest.mark.parametrize("field", ["os_type", "orders.os_type", "air_order.orders.os_type"])
def test_logical_declaration_can_create_first_mapping(field):
    docs = documents()
    del docs[MAPPING]
    claim = definition()
    plan = plan_for(claim, docs, source=f"订单终端对应逻辑字段 {field}。")
    plan.build()
    assert binding(plan, claim)["fields"] == ["orders.os_type"]
    assert docs[MODEL] == plan.docs[MODEL]


def test_verified_physical_column_creates_a_minimal_dataset_then_reuses_binding():
    claim = definition(CANDIDATE)
    plan = plan_for(claim)
    plan.build()
    item = binding(plan, claim)
    (model,) = [doc for path, doc in plan.docs.items() if path.startswith("semantic_models/")]
    (dataset,) = model["datasets"]
    assert dataset["source"] == TABLE
    assert dataset["nonportable_extensions"][0]["data"]["grain"] == ["order_no"]
    assert {f["expression"]["sql"] for f in dataset["fields"]} == {"order_no", "client_os"}
    assert item["fields"] == [dataset["name"] + ".client_os"]
    repeated = definition(CANDIDATE)
    second = plan_for(repeated, plan.docs)
    assert second.build() == []
    assert binding(second, repeated) == item


def test_filter_uses_existing_logical_aliases_without_changing_the_semantic_model():
    docs = documents()
    claim = definition(dict(CANDIDATE, proposed_predicate="paid_cny > 0"))
    plan = plan_for(claim, docs)
    plan.build()
    item = binding(plan, claim)
    assert item["fields"] == ["orders.os_type"]
    assert item["filter_predicate"] == "pay_amount > 0"
    assert plan.docs[MODEL] == docs[MODEL]
    assert plan.docs[MAPPING]["concept_mappings"][:-1] == docs[MAPPING]["concept_mappings"]


@pytest.mark.parametrize(
    "candidates,grain",
    [
        ([dict(physical_mapping_blocked=True)], ["order_no"]),
        ([dict(CANDIDATE, proposed_column="missing")], ["order_no"]),
        ([dict(CANDIDATE, proposed_table_ref="hive.other.eligible_orders")], ["order_no"]),
        ([dict(CANDIDATE, proposed_predicate="missing > 0")], ["order_no"]),
        ([dict(CANDIDATE, proposed_predicate="paid_cny > 0 OR 1=1")], ["order_no"]),
        ([CANDIDATE], []),
        ([CANDIDATE, dict(CANDIDATE, proposed_column="order_no")], ["order_no"]),
    ],
)
def test_unproven_candidates_never_create_bindings(candidates, grain):
    claim = definition(*candidates)
    plan = plan_for(claim, grain=grain)
    with pytest.raises(PlanBlocker, match="核实|歧义"):
        plan.build()
    assert not claim.mapping_refs
    assert not any(path.startswith(("mappings/", "semantic_models/")) for path in plan.docs)


@pytest.mark.parametrize("suffix", ["，角色 buyer", "，筛选仅限已付款", "，过滤退款订单"])
def test_unverified_restrictions_are_not_dropped(suffix):
    claim = definition(text=f"订单终端对应逻辑字段 os_type{suffix}。")
    plan = plan_for(claim, documents(), source=claim.statement.assertion)
    with pytest.raises(PlanBlocker):
        plan.build()
    assert not claim.mapping_refs


def test_no_candidate_or_knowledge_only_never_guesses_a_binding():
    for is_warehouse in (True, False):
        claim = definition() if is_warehouse else definition(CANDIDATE)
        plan = NativePlan({}, [claim], is_warehouse)
        plan.build()
        assert not claim.mapping_refs and not plan.physical
        assert all(p.startswith("ontology/") for p in plan.docs)


@pytest.mark.parametrize("payer_column", ["paid_cny", "client_os"])
def test_verified_role_aliases_coexist_but_unverified_role_is_blocked(payer_column):
    first = definition(
        dict(CANDIDATE, proposed_role_alias="buyer", role_verified=True),
        text="订单终端是下单人角色 buyer。",
    )
    second = definition(
        dict(CANDIDATE, proposed_column=payer_column, proposed_role_alias="payer"),
        text="订单终端是支付人角色 payer。",
    )
    plan = plan_for(
        first,
        source=f"下单人角色 buyer 用 client_os。\n支付人角色 payer 用 {payer_column}。",
    )
    second.sources.append(
        SimpleNamespace(anchor=dict(doc_id="doc", version_id="v", start_line=2, end_line=2))
    )
    plan.claims.append(second)
    plan.build()
    mapping = next(doc for path, doc in plan.docs.items() if path.startswith("mappings/"))
    assert not list(validate_tree(plan.docs, "warehouse"))
    assert binding(plan, first)["concept_ref"] == binding(plan, second)["concept_ref"]
    assert {
        item["role_alias"] for item in mapping["nonportable_extensions"][0]["data"]["bindings"]
    } == {"buyer", "payer"}
    assert (
        NativePlan(
            plan.docs,
            [first, second],
            True,
            zone_b_catalog=plan.zone_b_catalog,
            document_texts=plan.document_texts,
        ).build()
        == []
    )
    with pytest.raises(PlanBlocker):
        plan_for(
            definition(dict(CANDIDATE), text="订单终端是下单人角色 buyer。"),
            plan.docs,
        ).build()


@pytest.mark.parametrize("role", ["bad-role", "buyer", "pay"])
def test_role_needs_exact_frozen_proof_even_with_verified_flag(role):
    claim = definition(dict(CANDIDATE, proposed_role_alias=role, role_verified=True))
    with pytest.raises(PlanBlocker):
        plan_for(claim, source="订单终端角色 payer。").build()


@pytest.mark.parametrize(
    "source, role",
    [
        ("下单人用 client_os，支付人用 paid_cny。", None),
        ("角色 buyer 用 paid_cny，角色 payer 用 client_os。", "buyer"),
        ("角色 buyer 用 paid_cny 和角色 payer 用 client_os。", "buyer"),
        ("角色 buyer。另用 client_os。", "buyer"),
    ],
)
def test_role_and_column_require_direct_frozen_correspondence(source, role):
    claim = definition(dict(CANDIDATE, proposed_role_alias=role))
    plan = plan_for(claim, source=source)
    with pytest.raises(PlanBlocker) as blocked:
        plan.build()
    assert isinstance(blocked.value.__cause__, MappingUnproven)


def test_same_role_conflicts_on_field_or_filter():
    claim = definition(dict(CANDIDATE, proposed_role_alias="buyer"))
    plan = plan_for(claim, source="订单终端角色 buyer 用 client_os。")
    plan.build()
    ref = binding(plan, claim)["concept_ref"]
    owner = next(d for p, d in plan.docs.items() if p.startswith("ontology/"))
    for change in (dict(proposed_column="paid_cny"), dict(proposed_predicate="paid_cny > 0")):
        candidate = dict(CANDIDATE, proposed_role_alias="buyer", **change)
        updated = definition(candidate)
        other = plan_for(updated, source=f"角色 buyer 用 {candidate['proposed_column']}。")
        with pytest.raises(MappingAmbiguous):
            bind_definition(
                plan.docs, plan.zone_b_catalog, other._mapping_lines, updated, owner, ref
            )


def composite_plan(
    columns, *, source=f"客票的订单编号和渠道分别对应 {TABLE} 的 order_no、client_os。"
):
    docs = documents()
    concepts = docs[ONTOLOGY]["ontology"]
    concepts.append(
        dict(
            concepts[0],
            concept="Channel",
            annotations={
                "semantica": dict(schema_version=1, ref="concept:air__channel", display_name="渠道")
            },
        )
    )
    keys = ["code", "channel"]
    concepts.append(
        dict(
            concept="Ticket",
            type="EntityType",
            description="客票",
            identify_by=keys,
            relationships=[
                dict(
                    name=k,
                    roles=[dict(concept=c)],
                    verbalizes=["业务标识"],
                    annotations={"semantica": dict(schema_version=1, type="identified-by")},
                )
                for k, c in zip(keys, ["OrderCode", "Channel"], strict=True)
            ],
            annotations={
                "semantica": dict(schema_version=1, ref="concept:air__ticket", display_name="客票")
            },
        )
    )
    claim = definition(dict(proposed_table_ref=TABLE, proposed_columns=columns), target="客票")
    plan = plan_for(claim, docs, source=source)
    return (
        plan.docs,
        plan.zone_b_catalog,
        plan._mapping_lines,
        claim,
        plan.docs[ONTOLOGY],
        "concept:air__ticket",
    )


@pytest.mark.parametrize("cold", [True, False])
def test_composite_keys_align_relationships_with_ordered_fields(cold):
    args = composite_plan(["order_no", "client_os"])
    docs = args[0]
    if cold:
        del docs[MODEL], docs[MAPPING]
    ref = bind_definition(*args)
    assert bind_definition(*args) == ref
    assert not list(validate_tree(docs, "warehouse"))
    mapping = next(d for p, d in docs.items() if p.startswith("mappings/"))
    item = mapping["nonportable_extensions"][0]["data"]["bindings"][-1]
    names = ["order_no", "client_os"] if cold else ["order_code", "os_type"]
    assert item["composite_keys"] == names
    assert [f.split(".")[1] for f in item["fields"]] == names
    target = mapping["concept_mappings"][-1]["object_mappings"][0]
    assert target["referent_mappings"] == [
        dict(relationship=k, expression=f)
        for k, f in zip(["code", "channel"], item["fields"], strict=True)
    ]


@pytest.mark.parametrize(
    "columns",
    [
        ["order_no"],
        ["order_no", "missing"],
        ["order_no", "paid_cny"],
        ["order_no", "order_no"],
        ["client_os", "order_no"],
    ],
)
def test_composite_keys_cannot_be_partial_or_ungrounded(columns):
    with pytest.raises(MappingUnproven):
        bind_definition(*composite_plan(columns))


def test_composite_keys_require_each_named_attribute_in_identify_by_order():
    for source in (
        f"客票对应 {TABLE} 的 client_os、order_no。",
        f"客票的渠道和订单编号分别对应 {TABLE} 的 client_os、order_no。",
        "渠道对应 client_os，编号对应 order_no。",
        "列为 client_os、order_no。渠道对应 client_os，编号对应 order_no。",
    ):
        with pytest.raises(MappingUnproven):
            bind_definition(*composite_plan(["client_os", "order_no"], source=source))
    assert bind_definition(
        *composite_plan(
            ["order_no", "client_os"], source="订单编号对应 order_no，渠道对应 client_os。"
        )
    )


def test_multiple_definitions_on_the_same_table_extend_one_dataset_and_mapping():
    first = definition(CANDIDATE)
    second = definition(
        dict(CANDIDATE, proposed_column="paid_cny"),
        text="订单实付指订单支付的金额。",
        target="订单实付",
    )
    plan = plan_for(first)
    plan.claims.append(second)
    plan.build()
    assert binding(plan, first)["fields"][0].endswith(".client_os")
    assert binding(plan, second)["fields"][0].endswith(".paid_cny")
    assert len([p for p in plan.docs if p.startswith("semantic_models/")]) == 1


@pytest.mark.parametrize(
    "change", [dict(role_alias="buyer"), dict(filter_predicate="client_os = 1")]
)
def test_earlier_binding_restrictions_never_become_an_unfiltered_default(change):
    first = definition(CANDIDATE)
    plan = plan_for(first)
    plan.build()
    binding(plan, first).update(change)
    assert not list(validate_tree(plan.docs, "warehouse"))
    repeated = definition(CANDIDATE)
    with pytest.raises(PlanBlocker) as blocked:
        plan_for(repeated, plan.docs).build()
    assert blocked.value.code == "MAPPING_AMBIGUOUS"
    assert not repeated.mapping_refs


def test_no_binding_for_a_logical_field_absent_from_the_original_statement():
    claim = definition(text="订单终端对应逻辑字段 os_type。")
    with pytest.raises(PlanBlocker) as blocked:
        plan_for(claim, documents(), source="订单终端是支付时使用的终端。").build()
    assert blocked.value.code == "MAPPING_UNPROVEN"


def test_field_declaration_for_another_target_does_not_attach_to_this_claim():
    claim = definition()
    plan = plan_for(
        claim, documents(), source="订单终端与订单类型不同，订单类型对应逻辑字段 os_type。"
    )
    plan.build()
    assert not claim.mapping_refs and plan.docs[MAPPING] == plan.before[MAPPING]


def test_a_subspan_does_not_borrow_a_logical_field_from_elsewhere_on_the_line():
    claim = definition()
    source = claim.statement.assertion + "另一个场景中，订单终端对应逻辑字段 os_type。"
    plan = plan_for(claim, documents(), source=source)
    claim.sources[0].anchor.update(start_offset=0, end_offset=len(claim.statement.assertion))
    plan.build()
    assert not claim.mapping_refs
    assert plan.docs[MAPPING] == plan.before[MAPPING]


def test_ambiguous_logical_field_requires_model_qualification():
    docs = documents()
    del docs[MAPPING]
    duplicate = documents()[MODEL]
    duplicate["name"] = "other"
    duplicate["datasets"][0]["metrics"] = []
    docs["semantic_models/other.semantic_model.yaml"] = duplicate
    with pytest.raises(PlanBlocker) as blocked:
        plan_for(definition(), docs, source="订单终端对应逻辑字段 orders.os_type。").build()
    assert blocked.value.code == "MAPPING_AMBIGUOUS"
    claim = definition()
    plan = plan_for(claim, docs, source="订单终端对应逻辑字段 air_order.orders.os_type。")
    plan.build()
    assert binding(plan, claim)["fields"] == ["orders.os_type"]


def test_logical_and_physical_targets_must_agree():
    claim = definition(dict(CANDIDATE, proposed_column="paid_cny"))
    plan = plan_for(claim, documents(), source="订单终端对应逻辑字段 orders.os_type。")
    with pytest.raises(PlanBlocker) as blocked:
        plan.build()
    assert blocked.value.code == "MAPPING_UNPROVEN"
    assert plan.docs == plan.before and not claim.mapping_refs


def test_first_mapping_from_migration_reaches_approval(warehouse, sources):
    from native_adp_helpers import REVIEW, build_release, commit_adp, data, prepare
    from test_cross_doc_migration import migrate, upload
    from test_native_knowledge_topics import decide

    client = warehouse[0]
    prepare(warehouse)
    upload(client, "终端分析", [("订单终端", "definition", "订单终端对应逻辑字段 os_type。")])
    commit_adp(client, [f for f in native_files() if f["file_path"] != MAPPING])
    build_release(client)
    (run,) = migrate(client, "first-mapping")
    assert run["phase"] == "merged", run
    proposal = data(client.get(REVIEW + "/items/" + run["proposal_id"]))
    files = {f["file_path"]: f["structured_doc"] for f in proposal["files"]}
    (mapping,) = [doc for path, doc in files.items() if path.startswith("mappings/")]
    assert mapping["ontology_ref"]["name"] == "air"
    assert mapping["semantic_model_ref"]["name"] == "air_order"
    assert mapping["concept_mappings"][0]["object_mappings"] == [dict(expression="orders.os_type")]
    assert MODEL not in files
    data(decide(client, proposal))


def test_qualified_physical_column_and_declared_grain_must_match_the_pin():
    candidate = dict(CANDIDATE, proposed_column=TABLE + ".client_os")
    claim = definition(candidate, grain="order_no")
    plan = plan_for(claim)
    plan.build()
    assert binding(plan, claim)["fields"][0].endswith(".client_os")
    for unproven in (
        definition(candidate, grain="client_os"),
        definition(dict(CANDIDATE, proposed_column="other.client_os")),
    ):
        with pytest.raises(PlanBlocker) as blocked:
            plan_for(unproven).build()
        assert blocked.value.code == "MAPPING_UNPROVEN"


def physical_proposal(warehouse, *, automatic=False, column="client_os"):
    from native_adp_helpers import REVIEW, build_release, data, prepare
    from test_cross_doc_migration import ZONE, migrate
    from test_document_snapshots import confirm
    from test_stage1_semantic_v2 import Gateway as ExtractionGateway
    from test_stage2_semantic_v2 import Gateway, _set_obligation

    from semantica_agent.modules.operations.models import PlatformModelConfig

    client, _, factory, _ = warehouse
    prepare(warehouse)
    settings = client.app.state.settings
    settings.stage1_verification_protocol = "semantic_v2"
    settings.stage2_verification_protocol = "semantic_v2"
    settings.distillation_require_manual_approval = not automatic
    with factory.begin() as db:
        config = db.get(PlatformModelConfig, "default")
        config.secondary_verify_model = "second"
        settings.platform_model_budgets["second"] = settings.platform_model_budgets[
            config.default_verify_model
        ]

    rule = definition().statement
    text = f"{rule.assertion}来源表 {TABLE}，字段 {column}。"
    physical = dict(CANDIDATE, proposed_column=column)

    class Extraction(ExtractionGateway):
        def extract(self, spans, stage):
            data = super().extract(spans, stage)
            (mention,) = data["mentions"]
            mention.update(
                normalized_term=rule.target,
                business_domain=rule.business_domain,
                applicable_scope=rule.applicable_scope,
            )
            (candidate,) = data["candidates"]
            candidate.update(term=rule.target, summary=rule.assertion, **physical)
            return data

    class DefinitionGateway(Gateway):
        def respond(self, **kwargs):
            result = super().respond(**kwargs)
            if "inventories" in result:
                return _set_obligation(
                    result, kwargs["request"], "DEFINITION", "NEUTRAL", rule.assertion
                )
            if "core_definitions" in result:
                (claim,) = result["core_definitions"]
                claim["rule"] = rule.model_dump(exclude_none=False)
            return result

    extraction = Extraction()
    extraction.mode = "mapping"
    client.app.state.zone_a_migration_client = extraction
    body = text.encode()
    upload = data(
        client.post(ZONE + "/documents", files=[("files", ("terminal.md", body, "text/markdown"))])
    )["items"][0]
    task = data(client.post(f"{ZONE}/migration-tasks/{upload['task_id']}/run"))
    assert task["status"] == "migrating", task
    assert task["stage"] == "staged_candidate", task
    for stage in ("audit", "inventory"):
        assert len({model for op, model, _ in extraction.calls if op.startswith(stage)}) == 2
    confirm(client, settings, task)
    frozen = data(client.get(f"{ZONE}/documents/{upload['doc_id']}"))
    (candidate,) = frozen["structured_candidates"]
    assert physical.items() <= candidate.items()
    build_release(client)
    gateway = DefinitionGateway()
    (run,) = migrate(client, "first-physical-binding", model=gateway)
    audits = [p for _, kind, p in gateway.calls if kind == "AuditWireV3"]
    assert len(audits) == 2
    if column != "client_os":
        for payload in audits:
            (mention,) = payload["sources"][0]["mentions"]
            assert mention["physical_candidates"] == [dict(physical_mapping_blocked=True)]
        return run
    for payload in audits:
        (mention,) = payload["sources"][0]["mentions"]
        assert mention["physical_candidates"] == [dict(**physical, b_column_verified=True)]
    assert run["phase"] == "merged" and run["proposal_id"], run
    proposal = data(client.get(REVIEW + "/items/" + run["proposal_id"]))
    files = {f["file_path"]: f["structured_doc"] for f in proposal["files"]}
    assert {p.split("/")[0] for p in files} == {"ontology", "semantic_models", "mappings"}
    (model,) = [doc for path, doc in files.items() if path.startswith("semantic_models/")]
    (mapping,) = [doc for path, doc in files.items() if path.startswith("mappings/")]
    (dataset,) = model["datasets"]
    assert dataset["source"] == TABLE
    (bound,) = mapping["nonportable_extensions"][0]["data"]["bindings"]
    assert bound["fields"] == [dataset["name"] + ".client_os"]
    return proposal, mapping, dataset


@pytest.mark.parametrize("edit", [None, "binding", "column"])
def test_frozen_candidate_requires_the_same_physical_mapping_at_approval(warehouse, sources, edit):
    from native_adp_helpers import REVIEW, data
    from test_native_knowledge_topics import decide

    client = warehouse[0]
    proposal, mapping, dataset = physical_proposal(warehouse)
    if not edit:
        assert data(decide(client, proposal))["status"] == "approved"
        return
    if edit == "binding":
        other = dataset["name"] + ".order_no"
        mapping["concept_mappings"][0]["object_mappings"][0]["expression"] = other
        mapping["nonportable_extensions"][0]["data"]["bindings"][0]["fields"] = [other]
    else:
        field = next(f for f in dataset["fields"] if f["name"] == "client_os")
        field["expression"]["sql"] = "paid_cny"
    files = [
        {key: file[key] for key in ("file_path", "operation", "structured_doc")}
        for file in proposal["files"]
    ]
    path = f"{REVIEW}/items/{proposal['proposal_id']}"
    revised = data(client.patch(path + "/draft", json=dict(expected_revision=1, files=files)))
    response = decide(client, revised)
    assert response.status_code == 409 and response.json()["code"] == "SYNTHESIS_UNRESOLVED", (
        response.text
    )
    assert not data(client.get(path))["decisions"]


def test_complete_double_verification_can_auto_approve_first_binding(warehouse, sources):
    proposal, _, _ = physical_proposal(warehouse, automatic=True)
    assert proposal["status"] == "approved", proposal["summary"]
    assert proposal["commit_status"] == "queued"


def test_absent_b_column_remains_visible_even_if_both_models_pass(warehouse, sources):
    run = physical_proposal(warehouse, automatic=True, column="absent_os")
    assert run["phase"] == "blocked" and run["review_kind"] == "evidence", run
    assert run["blocker_code"] == "MAPPING_UNPROVEN" and not run["proposal_id"]
    assert "supplement" in run["available_actions"] and "keep" in run["available_actions"]
    assert "absent_os" not in run["blocker"]
