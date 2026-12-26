"""S06.5 regression cases at validation, compilation and export boundaries."""

from copy import deepcopy

import pytest
import yaml
from native_air import air_tree, reviewed
from sqlalchemy import event
from test_document_snapshots import kb as kb
from test_mapping_ledger import ledger as ledger
from test_native_scoped_metrics import extension
from test_zone_b_publication import warehouse as warehouse

from semantica_agent.modules.semantics.batch_validator import (
    BatchFileChangeInput,
    validate_zone_c_batch_overlay,
)
from semantica_agent.modules.semantics.dependencies import link_dependencies
from semantica_agent.modules.semantics.mapping_types import build_assets
from semantica_agent.modules.semantics.validator import validate_zone_c_document

ONT = "ontology/air.ontology.yaml"
MAP = "mappings/air.mapping.yaml"
SEM = "semantic_models/air.semantic_model.yaml"
AIRPORT = "concept:air__airport"
RULE = "rule:air__refund"
SEG = "segment:air__android"


@pytest.mark.parametrize("length", [4095, 4096, 4097])
def test_committed_yaml_reuse_preserves_content_and_independent_edits(monkeypatch, length):
    from unittest.mock import Mock

    from semantica_agent.modules.semantics import baselines as files
    from semantica_agent.modules.semantics.validator import StrictYamlError

    source = "fields: [{name: 航司}]\n#".ljust(length, "a")
    expected = {"fields": [{"name": "航司"}]}
    parse = Mock(wraps=files.load_zone_c)
    monkeypatch.setattr(files, "load_zone_c", parse)
    for pid in ("cache_a", "cache_b"):
        first = files.parse_file(pid, ONT, source)
        first["fields"][0]["name"] = "机场"
        assert files.parse_file(pid, ONT, source) == expected
        assert files.parse_file(pid, ONT, source.replace("航司", "机场")) == first
    assert parse.call_count == (4 if length <= 4096 else 6)
    for _ in range(2):
        with pytest.raises(StrictYamlError) as invalid:
            files.parse_file("cache_b", ONT, "name: a\nname: a")
        assert invalid.value.code == "SEMANTIC_DUPLICATE_KEY"


def tree():
    docs = air_tree()
    docs[ONT]["ontology"].append(
        dict(
            concept="Airport",
            type="ValueType",
            extends=["String"],
            description="民用机场",
            annotations=dict(semantica=dict(schema_version=1, ref=AIRPORT, display_name="机场")),
        )
    )
    rules = [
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
    docs[ONT]["annotations"] = dict(semantica=dict(schema_version=1, rules=rules))
    extension(docs[MAP])["segments"] = [
        dict(ref=SEG, display_name="安卓", dataset="sales", filter_predicate="os_type = 'android'")
    ]
    ds = docs[SEM]["datasets"][0]
    objects = []
    for role in ("departure", "arrival"):
        ds["fields"].append(dict(name=role, expression=dict(sql=role)))
        objects.append(dict(expression="sales." + role))
        extension(docs[MAP])["bindings"].append(
            dict(
                ref="binding:air__" + role,
                fields=["sales." + role],
                concept_ref=AIRPORT,
                role_alias=role,
            )
        )
    docs[MAP]["concept_mappings"].append(dict(concept="Airport", object_mappings=objects))
    metric = extension(ds["metrics"][0])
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


@pytest.mark.parametrize("role", ["arrival", "departure"])
@pytest.mark.parametrize("reverse", [True, False])
def test_role_selects_only_requested_binding_and_never_injects_segment(role, reverse):
    docs = tree()
    extension(docs[SEM]["datasets"][0]["metrics"][0])["dimension_roles"][AIRPORT] = role
    if reverse:
        extension(docs[MAP])["bindings"].reverse()
    result = validate(docs)
    assert result.valid, result.issues
    assets = build_assets(docs)
    link_dependencies(assets)
    metric = assets["metric:air__net_sales_amt"]
    for name in ("arrival", "departure"):
        assert (f"binding:air__{name}" in metric.sources) == (name == role)
    assert SEG not in metric.sources
    assert "field:air.sales.os_type" in assets[SEG].sources
    assert assets[RULE].sources == [AIRPORT] and not assets[RULE].sql_eligible
    del extension(docs[SEM]["datasets"][0]["metrics"][0])["dimension_roles"]
    assert not validate(docs).valid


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
    doc["annotations"]["semantica"]["rules"][0][field] = value
    assert not check().valid


def test_overrides_retirement_and_duplicate_rules_rejected():
    from copy import deepcopy

    for bad in (
        {"overrides": {"target_ref": RULE}},
        {"deprecated": {"replacement_ref": RULE}},
        {"concept_refs": ["concept:air__absent"]},
    ):
        docs = tree()
        docs[ONT]["annotations"]["semantica"]["rules"][0].update(bad)
        assert not validate(docs).valid
    docs = tree()
    rules = docs[ONT]["annotations"]["semantica"]["rules"]
    rules.append(deepcopy(rules[0]))
    assert not validate(docs).valid
    assert not validate({"overrides/air.ontology.yaml": tree()[ONT]}).valid


def test_compiled_knowledge_rule_and_reviewed_replacement(kb):
    from test_build_sources import compile_project

    client, _ = kb
    doc = tree()[ONT]
    for operation in ("create", "update"):
        rule = doc["annotations"]["semantica"]["rules"][0]
        if operation == "update":
            rule["description"] = "退票需补交凭证"
        reviewed(client, "proj_kb", {ONT: yaml.safe_dump(doc, allow_unicode=True)}, operation)
        nodes = {n["id"]: n for n in compile_project(client)["graph"]}
        assert nodes[RULE]["sources"] == [AIRPORT] and not nodes[RULE]["sql_eligible"]
        result = client.get(
            "/api/v1/knowledge/proj_kb/zone-c/entities", params=dict(entity_ref=RULE)
        )
        assert result.json()["data"]["selected_entity"]["structured_payload"] == rule


def test_reviewed_rules_keep_long_scope_out_of_the_short_subtype(kb):
    assert_rule_lengths(kb[0], "proj_kb")


def assert_rule_lengths(client, project_id):
    doc = tree()[ONT]
    rules = doc["annotations"]["semantica"]["rules"]
    original = rules.pop()
    for n in (1, 31, 32, 33, 192, 256, 257, 513):
        rules.append(
            dict(
                deepcopy(original),
                ref=f"{RULE}_{n}",
                scope="境" * n,
                display_name="票" * min(n, 256),
            )
        )
    reviewed(client, project_id, {ONT: yaml.safe_dump(doc, allow_unicode=True)})
    for rule in rules:
        result = client.get(
            f"/api/v1/knowledge/{project_id}/zone-c/entities", params=dict(entity_ref=rule["ref"])
        )
        entity = result.raise_for_status().json()["data"]["selected_entity"]
        assert entity["structured_payload"] == rule
        assert entity["sub_type"] is None
        assert entity["display_name"] == rule["display_name"]


def test_zone_c_metadata_pages_do_not_read_file_bodies_or_cache_a_previous_revision(kb):
    from unittest.mock import patch

    from test_build_sources import compile_project

    from semantica_agent.db.engine import create_session_factory
    from semantica_agent.modules.builds import sources
    from semantica_agent.modules.projects.models import Project
    from semantica_agent.modules.semantics.baselines import base_c_commit

    client, _ = kb
    engine = client.app.state.engine
    url = "/api/v1/knowledge/proj_kb/zone-c/files"
    docs = {}
    for i in range(5):
        title = f"air{i}"
        concept = dict(
            concept=f"Code{i}",
            type="ValueType",
            extends=["String"],
            description="航司编码",
            annotations=dict(
                semantica=dict(
                    schema_version=1, ref=f"concept:{title}__id", display_name=f"航司{i}"
                )
            ),
        )
        docs[f"ontology/{title}.ontology.yaml"] = yaml.safe_dump(
            dict(version="0.3.0.dev0", name=title, ontology=[concept]), allow_unicode=True
        )
    reviewed(client, "proj_kb", docs)
    target = next(iter(docs))
    body_reads = []

    def observe(conn, cursor, sql, *args):
        if "zone_c_files.yaml_content" in sql:
            body_reads.append(sql)

    for phase in ("create", "update"):
        if phase == "update":
            docs[target] = docs[target].replace("航司编码", "航司业务编码")
            reviewed(client, "proj_kb", {target: docs[target]}, phase)
        event.listen(engine, "before_cursor_execute", observe)
        try:
            with create_session_factory(engine)() as session:
                project = session.get(Project, "proj_kb")
                current = project.git_head
                project.git_head = "forced_head"
                assert base_c_commit(session, project) == "forced_head"
                project.git_head = None
                assert base_c_commit(session, project) == current
            pages = [
                client.get(url, params=dict(folder="ontology", page=i, page_size=2))
                .raise_for_status()
                .json()["data"]
                for i in range(1, 4)
            ]
        finally:
            event.remove(engine, "before_cursor_execute", observe)
        rows = [r for page in pages for r in page["items"]["items"]]
        assert [r["file_path"] for r in rows] == list(docs)
        assert all(page["selected_file"] is None for page in pages)
        detail = client.get(url, params=dict(path=target)).raise_for_status().json()["data"]
        assert yaml.safe_load(detail["selected_file"]["yaml_content"]) == yaml.safe_load(
            docs[target]
        )
        assert rows[0].items() <= detail["selected_file"].items()
        assert not body_reads
        with (
            patch.object(sources, "reviewed_files", wraps=sources.reviewed_files) as manifests,
            patch.object(
                sources, "verify_review_evidence", wraps=sources.verify_review_evidence
            ) as evidence,
        ):
            view = compile_project(client)
        assert view["reviews"].keys() == docs.keys()
        assert view["c_commit"] == current
        for verify in (manifests, evidence):
            ids = [call.args[0].revision_id for call in verify.call_args_list]
            assert len(ids) == len(set(ids)) == (1 if phase == "create" else 2)


def test_ossie_reports_unrepresentable_assets(warehouse):
    from native_adp_helpers import ONTOLOGY, build_release, commit_adp, data
    from test_native_scoped_metrics import files, prepare_tables, roles

    client = warehouse[0]
    prepare_tables(warehouse, routes=True)
    docs = roles()
    docs[ONTOLOGY]["annotations"] = {
        "semantica": {
            "schema_version": 1,
            "rules": [
                dict(
                    ref=RULE,
                    display_name="退款",
                    description="核对退款",
                    scope="机票",
                    concept_refs=[AIRPORT],
                )
            ],
        }
    }
    commit_adp(client, files(docs))
    build_release(client)
    issues = data(client.get("/api/v1/knowledge/proj_dw/export/ossie?preview=true"))["issues"]
    assert {RULE, SEG} <= {issue["ref"] for issue in issues}
    assert any("role_alias" in issue["reason"] for issue in issues)


@pytest.mark.parametrize(
    "predicate", ["os_platform_code = 'android'", "1=1", "os_type = 'android'; SELECT * FROM x"]
)
def test_segment_rejects_external_columns_and_uncontrolled_predicates(predicate):
    docs = tree()
    extension(docs[MAP])["segments"][0]["filter_predicate"] = predicate
    assert any(i.path.endswith("segments[0].filter_predicate") for i in validate(docs).issues)


@pytest.mark.parametrize(
    "bad", [dict(role_alias="departure"), dict(role_alias="a.b"), dict(deprecated=True)]
)
def test_roles_are_unique_and_retired_bindings_cannot_be_used(bad):
    docs = tree()
    extension(docs[MAP])["bindings"][-1].update(bad)
    assert not validate(docs).valid


def test_changed_mapping_must_not_make_existing_grouping_ambiguous():
    docs = tree()
    del extension(docs[SEM]["datasets"][0]["metrics"][0])["dimension_roles"]
    result = validate_zone_c_document(
        file_path=MAP, structured_doc=docs[MAP], peer_docs={ONT: docs[ONT], SEM: docs[SEM]}
    )
    assert not result.valid


@pytest.mark.parametrize(
    "formula",
    ["amount - refund", "销售额/人数", "（销售额－退款）÷人数", "单价 × 数量", "amount-refund"],
)
def test_rule_disallows_arithmetic_but_allows_calendar_dates(formula):
    for field in ("display_name", "description", "scope", "conditions", "exceptions"):
        docs = tree()
        rule = docs[ONT]["annotations"]["semantica"]["rules"][0]
        rule.update(description="自2026/01/01起办理，2026-12-31截止。", effective_to="2026-12-31")
        assert validate(docs).valid
        rule[field] = [formula] if field in ("conditions", "exceptions") else formula
        assert not validate(docs).valid, (field, formula)


def test_derived_grouping_requires_consistent_roles_on_both_dependencies():
    docs = tree()
    issued, refunded = docs[SEM]["datasets"][0]["metrics"][1:3]
    ratio = docs[SEM]["metrics"][0]
    for metric in (issued, refunded, ratio):
        extension(metric).update(
            supported_dimensions=[AIRPORT], dimension_roles={AIRPORT: "arrival"}
        )
    assert validate(docs).valid
    extension(refunded)["dimension_roles"][AIRPORT] = "missing"
    assert not validate(docs).valid
