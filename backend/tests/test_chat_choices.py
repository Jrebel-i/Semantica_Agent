"""Clarifications use only the published release and its live evidence fences."""

from itertools import product
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import Session
from test_build_sources import prepare_warehouse
from test_document_snapshots import kb as kb
from test_join_proofs import release
from test_zone_b_publication import warehouse as warehouse

from semantica_agent.modules.chat.choices import assess
from semantica_agent.modules.chat.producer import citations
from semantica_agent.modules.mcp import evidence
from semantica_agent.modules.projects.models import Project

SALES = "metric:air__net_sales_amt"
PLATING = "binding:air__sales_plating"
MAIN = "binding:air__sales_main"
ANDROID = "binding:air__sales_android"


def ask(client, question, pid="proj_dw", top_k=1, *, cli=False):
    state = client.app.state
    with Session(state.engine) as db:
        project = db.get(Project, pid)
        kind = project.project_type
        ctx = SimpleNamespace(
            project_id=pid, user_id=project.created_by, release_id=None, backend=None, evidence={}
        )
    if cli:
        ctx.sa_id = "test-cli"
    result, _ = evidence.search(
        state, SimpleNamespace(project_type=kind), ctx, dict(query=question, top_k=top_k)
    )
    decision = assess(state, ctx, result, kind, question)
    refs = {row["ref"] for row in citations(state, ctx, result)}
    assert all(option["evidence_ref"] in refs for option in decision.options)
    return decision, result, refs


@pytest.fixture
def published(warehouse):
    prepare_warehouse(warehouse)
    release(warehouse)
    return warehouse[0]


def test_one_ranked_hit_cannot_choose_between_exclusive_carriers(published):
    decision, result, refs = ask(published, "按承运人统计上月安卓端净销售额")
    assert not decision.reason and len(decision.options) == 2
    options = {row["key"]: row for row in decision.options}
    assert "承运人" in decision.question
    for key, label, usage, binding in [
        ("plating_carrier", "出票", "签发", PLATING),
        ("main_carrier", "主飞", "执飞", MAIN),
    ]:
        choice = options[key]
        assert label in choice["title"] and usage in choice["description"]
        assert choice["evidence_ref"] == "concept:air__" + key
        assert set(choice["selected_refs"]) == {SALES, ANDROID, binding}
        assert choice["can_generate_sql"]
        assert set(choice["selected_refs"]) <= refs
    assert result["ambiguity_candidates"][0]["term"] == "承运人"


def test_quarantined_net_count_cannot_fall_back_to_raw_or_ask_for_carrier(published, warehouse):
    from warehouse_build_helpers import _next

    gateway = warehouse[1]
    next(row for row in gateway.tables_rows if row["column_name"] == "refund_ticket_cnt")[
        "column_name"
    ] = "refund_new"
    _next(warehouse)
    decision, result, refs = ask(published, "按承运人统计上月净出票量", top_k=8)
    notice = decision.execution_notice
    assert not decision.reason and notice and "净出票量" in notice and "隔离" in notice
    assert not decision.options and not decision.can_generate_sql
    assert "metric:air__net_ticket_cnt" in refs
    assert "原始出票张数" not in notice and "refund_new" not in notice
    assert all(
        not h.get("dialect_expressions")
        for h in result["c_zone_hits"]
        if h["entity_ref"] == "metric:air__net_ticket_cnt"
    )


def test_explicit_scope_uses_its_dataset_or_stops_before_sql(published):
    for k in (1, 2, 8):
        missing, _, _ = ask(published, "按安卓端统计原始出票张数", top_k=k)
        assert missing.reason and not missing.can_generate_sql and not missing.selected_refs
        decision, result, refs = ask(published, "按出票承运人统计上月净销售额", top_k=k)
        assert not decision.reason and not decision.options and decision.can_generate_sql
        assert set(decision.selected_refs) == {SALES, PLATING}
        assert result["b_zone_tables"] and "concept:air__plating_carrier" in refs
        assert not result["ambiguity_candidates"]


def test_knowledge_ambiguity_has_visible_sources_without_bindings_or_tables(kb):
    from native_air import reviewed
    from test_build_incremental import execute, submit
    from test_zone_c_git_commit import _air_docs

    client, _ = kb
    source = "ontology/air.ontology.yaml"
    reviewed(client, "proj_kb", {source: _air_docs()[source]})
    execute(client, submit(client, "full"))
    decision, result, refs = ask(client, "如何理解承运人", "proj_kb")
    assert len(decision.options) == 2 and not decision.reason
    assert not result["b_zone_tables"]
    assert all(not row["selected_refs"] and not row["can_generate_sql"] for row in decision.options)
    assert all(ref.startswith("concept:") for ref in refs)
    single, _, _ = ask(client, "安卓端", "proj_kb")
    assert not single.options and not single.reason and not single.can_generate_sql


def test_role_aliases_are_not_silently_swapped_by_metric_selection(warehouse, monkeypatch):
    import yaml
    from test_semantic_extensions import tree

    docs = {path: yaml.safe_dump(doc, allow_unicode=True) for path, doc in tree().items()}
    monkeypatch.setattr("test_build_sources._air_docs", lambda: docs)
    prepare_warehouse(warehouse)
    release(warehouse)
    client = warehouse[0]
    roles, _, _ = ask(client, "机场")
    assert {row["key"] for row in roles.options} == {"arrival", "departure"}
    assert all(row["selected_refs"] == ["binding:air__" + row["key"]] for row in roles.options)
    one, _, _ = ask(client, "departure 机场")
    assert not one.options and one.selected_refs == ["binding:air__departure"]
    locked, _, _ = ask(client, "按机场统计净销售额")
    assert set(locked.selected_refs) == {"binding:air__arrival", SALES}
    wrong, _, _ = ask(client, "按 departure 机场统计净销售额")
    assert wrong.reason and not wrong.can_generate_sql
    multi, _, _ = ask(client, "按机场和承运人统计")
    assert multi.reason and not multi.options and not multi.can_generate_sql


def test_only_active_visible_document_definitions_can_offer_two_to_five_scopes(kb):
    from test_build_incremental import execute, submit
    from test_document_migration import _FakeDualModelClient
    from test_document_snapshots import confirm, stage

    client, settings = kb

    class Scoped(_FakeDualModelClient):
        def generate_structured_candidates(self, **kwargs):
            data = super().generate_structured_candidates(**kwargs)
            data["mentions"][0].update(business_domain=self.domain)
            return data

    model = Scoped()
    client.app.state.zone_a_migration_client = model
    for index, domain in enumerate(("机票", "酒店", "火车", "汽车", "邮轮", "度假"), 1):
        model.domain = domain
        confirm(client, settings, stage(client, domain, filename=f"{index}.md"))
        if index in (2, 5, 6):
            execute(client, submit(client, "full"))
            decision, _, refs = ask(client, "有效订单", "proj_kb", top_k=1)
            assert not decision.can_generate_sql
            if index <= 5:
                assert len(decision.options) == index and not decision.reason
                assert len(refs) == index
                scoped, _, chosen = ask(client, "酒店有效订单", "proj_kb", top_k=1)
                assert (
                    not scoped.options and not scoped.reason and chosen == {"quick_base/2.md#L1-L3"}
                )
            else:
                assert decision.reason and not decision.options


def test_no_sql_for_empty_or_unrelated_evidence_and_conflicting_explicit_roles(published):
    missing, _, _ = ask(published, "xyzmissing")
    assert missing.reason and not missing.can_generate_sql
    both, _, _ = ask(published, "出票承运人或主飞承运人统计净销售额")
    assert {o["key"] for o in both.options} == {"plating_carrier", "main_carrier"}
    variant, _, _ = ask(published, "统计净出票量")
    assert not variant.can_generate_sql


def test_shared_metric_alias_requires_one_verified_formula(warehouse, monkeypatch):
    import yaml
    from test_zone_c_git_commit import _air_docs

    docs = _air_docs()
    path = "semantic_models/air.semantic_model.yaml"
    semantic = yaml.safe_load(docs[path])
    for entry, alias in zip(semantic["datasets"][0]["metrics"][1:3], ("Tix", "tIX"), strict=True):
        entry["ai_context"] = {"synonyms": ["业务张数", alias]}
    docs[path] = yaml.safe_dump(semantic, allow_unicode=True)
    monkeypatch.setattr("test_build_sources._air_docs", lambda: docs)
    prepare_warehouse(warehouse)
    release(warehouse)
    for term in ["业务张数", *map("".join, product("Tt", "Ii", "Xx"))]:
        decision, _, _ = ask(warehouse[0], "统计" + term)
        assert {row["key"] for row in decision.options} == {
            "metric:air__raw_issue_ticket_cnt",
            "metric:air__refund_ticket_cnt",
        }
        assert all(row["selected_refs"] == [row["key"]] for row in decision.options)


def test_a_warehouse_document_alone_can_explain_but_never_authorize_sql(warehouse):
    from test_agent_runners_and_probes import PLAT_LITELLM_SECRET
    from test_document_migration import _FakeDualModelClient
    from test_document_snapshots import publish_version
    from test_query_grain import LEFT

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
    prepare_warehouse(warehouse)
    release(warehouse)
    explain, result, _ = ask(client, "有效订单")
    assert result["a_zone_chunks"] and not result["c_zone_hits"] and not result["b_zone_tables"]
    assert not explain.can_generate_sql and not explain.reason
    for question in (
        "统计有效订单量",
        "查询有效订单并生成 SQL",
        LEFT + " 统计有效订单量",
        "按承运人统计有效订单量",
    ):
        missing, _, _ = ask(client, question, top_k=8)
        assert missing.reason and not missing.can_generate_sql and not missing.selected_refs
    discovery, _, _ = ask(client, LEFT, top_k=8)
    assert discovery.answer_mode == "metadata_discovery" and not discovery.can_generate_sql
    assert "已有 C 区声明" in discovery.execution_notice
    physical, _, _ = ask(client, LEFT, top_k=8, cli=True)
    assert physical.answer_mode == "physical_check" and physical.can_generate_sql
