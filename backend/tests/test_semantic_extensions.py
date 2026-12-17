"""S06.5 regression cases at validation, compilation and export boundaries."""

from pathlib import Path

import pytest
import yaml
from test_document_snapshots import kb as kb
from test_mapping_ledger import ledger as ledger
from test_zone_b_publication import warehouse as warehouse

from semantica_agent.modules.semantics.batch_validator import (
    BatchFileChangeInput,
    validate_zone_c_batch_overlay,
)
from semantica_agent.modules.semantics.dependencies import link_dependencies
from semantica_agent.modules.semantics.mapping_types import build_assets
from semantica_agent.modules.semantics.validator import validate_zone_c_document

ROOT = Path(__file__).parents[2] / "init/c_zone"
ONT = "ontology/air.yaml"
MAP = "mappings/air.mapping.yaml"
SEM = "semantic/air.yaml"
AIRPORT = "concept:air__airport"
RULE = "rule:air__refund"
SEG = "segment:air__android"


def tree():
    docs = {p: yaml.safe_load((ROOT / p).read_text()) for p in (ONT, MAP, SEM)}
    docs[ONT]["concepts"].append(
        dict(
            ref=AIRPORT,
            origin="manual",
            concept_type="ValueType",
            extends="String",
            display_name="机场",
            description="民用机场",
        )
    )
    docs[ONT]["rules"] = [
        dict(
            ref=RULE,
            display_name="退票",
            description="退票需原出票人办理",
            concept_refs=[AIRPORT],
            scope="境内",
            effective_from="2026-01-01",
            exceptions=["婴儿票"],
        )
    ]
    docs[MAP]["segments"] = [
        dict(ref=SEG, display_name="安卓", dataset="sales", filter_predicate="os_type = 'android'")
    ]
    for role in ("departure", "arrival"):
        docs[MAP]["datasets"][0]["fields"][role] = dict(column=role)
        docs[MAP]["concept_mappings"].append(
            dict(
                ref="binding:air__" + role,
                dataset="sales",
                field=role,
                concept_ref=AIRPORT,
                role_alias=role,
            )
        )
    metric = docs[SEM]["metrics"][0]
    metric.update(supported_dimensions=[AIRPORT], dimension_roles={AIRPORT: "arrival"}, unit="元")
    return docs


def validate(docs):
    return validate_zone_c_batch_overlay(
        baseline_files={},
        project_type="warehouse",
        changes=[
            BatchFileChangeInput(path, "create", structured_doc=doc) for path, doc in docs.items()
        ],
    )


def test_role_selects_only_requested_binding_and_never_injects_segment():
    docs = tree()
    result = validate(docs)
    assert result.valid, result.issues
    assets = build_assets(docs)
    link_dependencies(assets)
    metric = assets["metric:air__net_sales_amt"]
    assert "binding:air__arrival" in metric.sources
    assert "binding:air__departure" not in metric.sources and SEG not in metric.sources
    assert "field:sales.os_type" in assets[SEG].sources
    assert assets[RULE].sources == [AIRPORT] and not assets[RULE].sql_eligible
    del docs[SEM]["metrics"][0]["dimension_roles"]
    assert "SEMANTIC_ROLE_REQUIRED" in {i.code for i in validate(docs).issues}


@pytest.mark.parametrize(
    "field,value",
    [
        ("description", "SUM(revenue)"),
        ("scope", "hive.air.orders"),
        ("exceptions", ["select id from t"]),
        ("effective_from", "2026-02-30"),
        ("source", "self"),
        ("concept_refs", ["concept:other__unknown"]),
    ],
)
def test_knowledge_only_rule(field, value):
    doc = tree()[ONT]

    def check():
        return validate_zone_c_document(
            file_path=ONT, structured_doc=doc, project_type="knowledge_only"
        )

    assert check().valid
    doc["rules"][0][field] = value
    assert not check().valid


def test_explicit_override_requires_original_digest_and_changes_effective_definition():
    import hashlib
    import json

    docs = tree()
    rule = docs[ONT]["rules"][0]
    digest = hashlib.sha256(
        json.dumps(rule, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    entry = dict(
        rule, description="退款仅退原支付渠道", overrides=dict(target_ref=RULE, base_sha256=digest)
    )
    path = "overrides/air.yaml"
    docs[path] = dict(layer="ontology", template_version=3, rules=[entry])
    assert validate(docs).valid
    assert build_assets(docs)[RULE].payload == entry
    docs["overrides/again.yaml"] = docs[path]
    assert not validate(docs).valid
    del docs["overrides/again.yaml"]
    entry["overrides"]["target_ref"] = AIRPORT
    assert not validate(docs).valid
    entry["overrides"]["target_ref"] = RULE
    rule["scope"] = "国际"
    assert not validate(docs).valid
    del entry["overrides"]
    assert not validate(docs).valid


def test_deprecation_cannot_orphan_scenario_or_active_rule():
    docs = tree()
    docs["scenarios/air.yaml"] = dict(
        layer="scenario",
        template_version=1,
        scenarios=[
            dict(
                ref="scenario:air__adp",
                display_name="ADP",
                description="机场",
                concept_refs=[AIRPORT],
            )
        ],
    )
    docs[ONT]["concepts"][-1]["deprecated"] = dict(reason="合并")
    result = validate(docs)
    assert not result.valid
    assert {"scenarios/air.yaml", ONT} <= {i.file_path for i in result.issues}
    rules = docs[ONT]["rules"]
    del docs[ONT]["concepts"][-1]["deprecated"]
    rules[0]["deprecated"] = dict(reason="废弃", replacement_ref="rule:air__new")
    assert not validate(docs).valid
    rules.append(
        dict(rules[0], ref="rule:air__new", deprecated=dict(reason="循环", replacement_ref=RULE))
    )
    assert not validate(docs).valid
    del rules[-1]["deprecated"]
    assert validate(docs).valid


def test_compiled_knowledge_rule_is_explainable_and_historical_items_are_excluded(kb):
    from test_build_sources import compile_project

    from semantica_agent.modules.semantics.usecases import commit_zone_c_file_baseline

    client, _ = kb
    doc = tree()[ONT]
    doc["rules"].append(
        dict(
            doc["rules"][0],
            ref="rule:air__old",
            deprecated=dict(reason="替换", replacement_ref=RULE),
        )
    )
    commit_zone_c_file_baseline(
        client.app.state.engine,
        "proj_kb",
        file_path=ONT,
        yaml_content=yaml.safe_dump(doc, allow_unicode=True),
        actor_user_id="maintainer",
        zone_c_git_root=client.app.state.settings.resolved_zone_c_git_root,
    )
    view = compile_project(client)
    nodes = {node["id"]: node for node in view["graph"]}
    assert nodes[RULE]["sources"] == [AIRPORT] and not nodes[RULE]["sql_eligible"]
    assert "rule:air__old" not in nodes
    result = client.get(
        "/api/v1/knowledge/proj_kb/zone-c/entities",
        params={"entity_kind": "rule", "entity_ref": RULE},
    )
    assert result.status_code == 200
    assert result.json()["data"]["selected_entity"]["structured_payload"] == doc["rules"][0]


def test_ossie_reports_unrepresentable_assets(warehouse):
    from test_build_sources import compile_project, prepare_warehouse

    from semantica_agent.modules.builds.views import ReleaseView
    from semantica_agent.modules.semantics.ossie import convert
    from semantica_agent.modules.semantics.usecases import commit_zone_c_file_baseline

    client, *_ = warehouse
    prepare_warehouse(warehouse)
    docs = tree()
    for path in (ONT, MAP, SEM):
        commit_zone_c_file_baseline(
            client.app.state.engine,
            "proj_dw",
            file_path=path,
            yaml_content=yaml.safe_dump(docs[path], allow_unicode=True),
            actor_user_id="maintainer",
            zone_c_git_root=client.app.state.settings.resolved_zone_c_git_root,
        )
    view = compile_project(client, "proj_dw")
    report, _ = convert(ReleaseView("proj_dw", "r1", view))
    refs = {i.ref for i in report.issues}
    assert {RULE, SEG} <= refs
    assert any("role_alias" in i.reason for i in report.issues)


@pytest.mark.parametrize(
    "predicate", ["os_platform_code = 'android'", "1=1", "os_type = 'android'; SELECT * FROM x"]
)
def test_segment_rejects_external_columns_and_uncontrolled_predicates(predicate):
    docs = tree()
    docs[MAP]["segments"][0]["filter_predicate"] = predicate
    assert "segments[0].filter_predicate" in {i.path for i in validate(docs).issues}


def test_roles_are_unique_and_retired_bindings_cannot_be_used():
    docs = tree()
    binding = docs[MAP]["concept_mappings"][-1]
    binding["role_alias"] = "departure"
    assert not validate(docs).valid
    binding["role_alias"] = "arrival"
    binding["deprecated"] = {"reason": "下线"}
    assert not validate(docs).valid


def test_changed_mapping_must_not_make_existing_grouping_ambiguous():
    docs = tree()
    del docs[SEM]["metrics"][0]["dimension_roles"]
    result = validate_zone_c_document(
        file_path=MAP, structured_doc=docs[MAP], peer_docs={ONT: docs[ONT], SEM: docs[SEM]}
    )
    assert "SEMANTIC_ROLE_REQUIRED" in {i.code for i in result.issues}


def test_approved_base_and_effective_override_remain_inspectable(kb):
    from test_build_sources import compile_project

    from semantica_agent.modules.semantics.usecases import commit_zone_c_file_baseline

    client, _ = kb

    def apply(path, doc):
        commit_zone_c_file_baseline(
            client.app.state.engine,
            "proj_kb",
            file_path=path,
            yaml_content=yaml.safe_dump(doc, allow_unicode=True),
            actor_user_id="maintainer",
            zone_c_git_root=client.app.state.settings.resolved_zone_c_git_root,
        )

    def detail():
        return client.get(
            "/api/v1/knowledge/proj_kb/zone-c/entities", params={"entity_ref": RULE}
        ).json()["data"]["selected_entity"]

    base = tree()[ONT]
    apply(ONT, base)
    selected = detail()
    change = dict(
        base["rules"][0],
        description="仅限原路退还",
        overrides=dict(target_ref=RULE, base_sha256=selected["definition_sha256"]),
    )
    apply("overrides/refund.yaml", dict(layer="ontology", template_version=3, rules=[change]))
    selected = detail()
    assert selected["override_source"] == ONT
    assert (
        "退票需原出票人办理" in selected["override_diff"]
        and "仅限原路退还" in selected["override_diff"]
    )
    assert [n["payload"] for n in compile_project(client)["graph"] if n["id"] == RULE] == [change]


def test_mapping_role_alias_reaches_preview_and_keeps_default_compatible(ledger):
    from test_mapping_ledger import URL

    client, *_ = ledger
    data = client.get(URL).json()["data"]
    payload = dict(
        batch_id="b2",
        commit_sha=data["commit_sha"],
        action="bind",
        dataset="tickets",
        field="terminal_id",
        concept_ref="concept:air__carrier_code",
        role_alias="arrival",
    )
    r = client.post(URL + "/preview", json=payload)
    assert r.status_code == 200, r.text
    assert (
        yaml.safe_load(r.json()["data"]["yaml_content"])["concept_mappings"][-1]["role_alias"]
        == "arrival"
    )
    assert client.post(URL + "/preview", json={**payload, "role_alias": "a.b"}).status_code == 422


def test_extension_templates_and_schema_match():
    from jsonschema import Draft202012Validator

    design = yaml.safe_load((ROOT / "templates/assets.schema.yaml").read_text())
    archived = (
        Path(__file__).parents[1] / "src/semantica_agent/modules/semantics/assets.schema.yaml"
    )
    assert design == yaml.safe_load(archived.read_text())
    docs = {}
    for path in (ONT, MAP, SEM):
        doc = yaml.safe_load((ROOT / "templates/roles" / path).read_text())
        Draft202012Validator(design).validate(doc)
        docs[path] = doc
    result = validate(docs)
    assert not result.valid
    assert any(issue.code == "SEMANTIC_INVALID_PATH" for issue in result.issues)


def test_derived_grouping_resolves_single_roles_across_datasets():
    docs = tree()
    docs[MAP]["datasets"][1]["fields"]["arrival"] = {"column": "arrival"}
    arrival = docs[MAP]["concept_mappings"][-1]
    arrival.update(dataset="tickets")
    _, issued, refunded, ratio, _ = docs[SEM]["metrics"]
    docs[SEM]["metrics"] = [issued, refunded, ratio]
    for metric in docs[SEM]["metrics"]:
        metric["supported_dimensions"] = [AIRPORT]
    refunded.update(dataset="tickets", expression=dict(sql="COUNT(ticket_no)"))
    ratio["expression"]["sql"] = ratio["expression"]["sql"].replace(
        "sales.refund_ticket_cnt", "tickets.refund_ticket_cnt"
    )
    result = validate(docs)
    assert [(i.path, i.code) for i in result.issues] == [
        ("metrics[2].supported_dimensions[0]", "SEMANTIC_ROLE_REQUIRED")
    ]
    arrival["role_alias"] = "departure"
    assert validate(docs).valid
    ratio["dimension_roles"] = {AIRPORT: "departure"}
    assert validate(docs).valid
    ratio["dimension_roles"] = {AIRPORT: "arrival"}
    assert not validate(docs).valid


@pytest.mark.parametrize("separate_file", [True, False])
def test_replacing_a_default_join_keeps_history_without_claiming_two_defaults(separate_file):
    from test_mapping_physical import _air, _tables

    from semantica_agent.modules.semantics.physical import check_physical

    docs = {p: yaml.safe_load((ROOT / p).read_text()) for p in (ONT, MAP, SEM)}
    old = docs[MAP]["joins"][0]
    new = dict(old, ref="join:air__replacement")
    old["deprecated"] = dict(reason="更新路径", replacement_ref=new["ref"])
    if separate_file:
        docs["mappings/replacement.yaml"] = dict(
            layer="mapping",
            template_version=1,
            ref="mapping:air__replacement",
            approval_policy="manual_required",
            segments=[tree()[MAP]["segments"][0]],
            joins=[new],
        )
    else:
        docs[MAP]["joins"].append(new)
    result = validate(docs)
    assert result.valid, result.issues
    assets = build_assets(docs)
    _, rows = _air()
    check_physical(assets, _tables(rows), {})
    link_dependencies(assets)
    assert assets[old["ref"]].status == "deprecated"
    active = assets[new["ref"]]
    assert "该路径不是唯一默认关联" not in active.issues
    assert active.status == "unverified" and not active.sql_eligible
    del old["deprecated"]
    assert "SEMANTIC_MULTIPLE_DEFAULT_JOINS" in {i.code for i in validate(docs).issues}


@pytest.mark.parametrize(
    "formula",
    ["amount - refund", "销售额/人数", "（销售额－退款）÷人数", "单价 × 数量", "amount-refund"],
)
def test_rule_disallows_arithmetic_but_allows_calendar_dates(formula):
    doc = tree()[ONT]
    rule = doc["rules"][0]
    rule.update(description="自2026-01-01起办理，2026-12-31截止。", effective_to="2026-12-31")
    assert validate_zone_c_document(
        file_path=ONT, structured_doc=doc, project_type="knowledge_only"
    ).valid
    rule["exceptions"] = [formula]
    result = validate_zone_c_document(
        file_path=ONT, structured_doc=doc, project_type="knowledge_only"
    )
    assert [(i.path, i.code) for i in result.issues] == [
        ("rules[0].exceptions[0]", "SEMANTIC_RULE_FORBIDDEN_EXPRESSION")
    ]


def test_rule_allows_slash_dates_in_business_text():
    doc = tree()[ONT]
    doc["rules"][0]["description"] = "自2026/01/01起办理，2026/12/31截止。"
    assert validate_zone_c_document(
        file_path=ONT, structured_doc=doc, project_type="knowledge_only"
    ).valid


def test_derived_grouping_resolves_roles_across_two_default_joins():
    docs = tree()
    mapping = docs[MAP]
    sales, _, terminals = mapping["datasets"]
    sales["fields"]["terminal_id"] = dict(column="terminal_id")
    mapping["datasets"].append(
        dict(terminals, name="stations", table_ref="hive.air_dw.dim_station")
    )
    mapping["joins"].append(
        dict(
            mapping["joins"][0],
            **{"from": "sales", "to": "stations", "ref": "join:air__sales_station"},
        )
    )
    departure, arrival = mapping["concept_mappings"][-2:]
    departure.update(dataset="stations", field="os")
    arrival.update(dataset="terminals", field="os")
    _, issued, refunded, ratio, _ = docs[SEM]["metrics"]
    docs[SEM]["metrics"] = [issued, refunded, ratio]
    for metric in docs[SEM]["metrics"]:
        metric["supported_dimensions"] = [AIRPORT]
    refunded.update(dataset="tickets", expression=dict(sql="COUNT(ticket_no)"))
    ratio["expression"]["sql"] = ratio["expression"]["sql"].replace(
        "sales.refund_ticket_cnt", "tickets.refund_ticket_cnt"
    )
    result = validate(docs)
    assert [(i.path, i.code) for i in result.issues] == [
        ("metrics[2].supported_dimensions[0]", "SEMANTIC_ROLE_REQUIRED")
    ]
    arrival["role_alias"] = "departure"
    assert validate(docs).valid
    for metric in docs[SEM]["metrics"]:
        metric["dimension_roles"] = {AIRPORT: "departure"}
    assert validate(docs).valid
    assets = build_assets(docs)
    link_dependencies(assets)
    assert {departure["ref"], mapping["joins"][1]["ref"]} <= set(assets[issued["ref"]].sources)
    assert {arrival["ref"], mapping["joins"][0]["ref"]} <= set(assets[refunded["ref"]].sources)
    refunded["dimension_roles"] = {AIRPORT: "arrival"}
    assert "SEMANTIC_INVALID_ROLE" in {i.code for i in validate(docs).issues}
