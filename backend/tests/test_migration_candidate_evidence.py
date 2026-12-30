from types import SimpleNamespace

import pytest

from semantica_agent.modules.distillation.evidence_ledger import mention_context
from semantica_agent.modules.distillation.mapping_evidence import (
    CandidateIndex,
    CandidateRecallIndex,
    classify_binding_need,
    receipts_for,
    select_verified_recall_candidate,
)

TABLE = "hive.air_dw.orders"
POSITION = dict(section_id="s", start_line=1, end_line=1)
SOURCE = f"订单终端对应 {TABLE} 的 client_os。"
MENTION = dict(**POSITION, normalized_term="订单终端", statement_type="definition", mention_id="a")
MAPPING = dict(proposed_table_ref=TABLE, proposed_column="client_os")
CANDIDATE = dict(**POSITION, term="订单终端", **MAPPING, summary="无关的描述")
MANIFEST = dict(
    graph=[
        dict(
            zone="B",
            kind="table",
            id="table:" + TABLE,
            payload=dict(
                query_policy="queryable",
                table_fqn=TABLE,
                columns=[dict(name="client_os", comment="不应发给模型")],
            ),
        )
    ],
    quarantine={},
)


def read(candidates, mention=MENTION, *, manifest=MANIFEST, text=SOURCE):
    index = CandidateIndex(manifest)
    index.load_document(dict(candidates=candidates))
    return index.enrich(mention, text)


def test_project_just_the_same_definition_and_its_checked_columns():
    result = read([CANDIDATE, CANDIDATE])
    expected = [dict(**MAPPING, b_column_verified=True)]
    assert "physical_candidates" not in MENTION
    assert mention_context(result)["physical_candidates"] == expected
    other = dict(mention_context(result), mention_id="b", physical_candidates=[{}])
    row = SimpleNamespace(
        mentions=[other, result],
        rules=[
            dict(fingerprint="f", mention_ids=["a"]),
            dict(fingerprint="other", mention_ids=["b"]),
        ],
    )
    assert receipts_for([row], "f") == expected
    assert receipts_for([row], "unknown") == []


@pytest.mark.parametrize(
    "changed",
    [
        dict(section_id="other"),
        dict(start_offset=1, end_offset=9),
        dict(start_line=2, end_line=2),
        dict(term="交易金额"),
    ],
)
def test_never_borrow_a_mapping_from_another_span_or_target(changed):
    assert read([dict(CANDIDATE, **changed)]) == MENTION
    assert (
        read([CANDIDATE], dict(MENTION, statement_type="formula")).get("physical_candidates")
        is None
    )
    index = CandidateIndex(MANIFEST)
    index.load_document(dict(candidates=[CANDIDATE]))
    index.load_document(dict(candidates=[]))
    assert index.enrich(MENTION, SOURCE) == MENTION


@pytest.mark.parametrize(
    "candidate",
    [
        dict(CANDIDATE, proposed_column="client"),
        dict(CANDIDATE, proposed_predicate="paid > 0"),
        dict(CANDIDATE, physical_mapping_blocked=True),
        dict(CANDIDATE, proposed_table_ref=None),
    ],
)
def test_unsupported_bindings_remain_blockers_without_revealing_the_candidate(candidate):
    result = read([candidate], text=SOURCE + " WHERE NOT (paid > 0)")
    assert result["physical_candidates"] == [{"physical_mapping_blocked": True}]


def test_quarantine_and_duplicate_candidates_cannot_turn_into_a_unique_match():
    denied = dict(MANIFEST, quarantine={"table:" + TABLE: ["scope"]})
    result = read([CANDIDATE], manifest=denied)
    assert result["physical_candidates"] == [{"physical_mapping_blocked": True}]
    both = read([CANDIDATE, dict(CANDIDATE, proposed_column="other")])
    assert len(both["physical_candidates"]) == 2
    assert both["physical_candidates"][1]["physical_mapping_blocked"]


def test_recall_is_bounded_and_excludes_quarantined_or_unqueryable_tables():
    manifest = {
        "quarantine": {"table:hive.air_dw.hidden": ["isolated"]},
        "graph": [
            dict(
                zone="B",
                kind="table",
                id="table:" + TABLE,
                payload=dict(
                    MANIFEST["graph"][0]["payload"],
                    columns=[dict(name="client_os", comment="订单终端")],
                ),
            ),
            *MANIFEST["graph"][1:],
            dict(
                zone="B",
                kind="table",
                id="table:hive.air_dw.hidden",
                payload=dict(
                    query_policy="queryable",
                    table_fqn="hive.air_dw.hidden",
                    columns=[dict(name="client_os", comment="订单终端")],
                ),
            ),
            dict(
                zone="B",
                kind="table",
                id="table:hive.air_dw.denied",
                payload=dict(
                    query_policy="denied",
                    table_fqn="hive.air_dw.denied",
                    columns=[dict(name="client_os", comment="订单终端")],
                ),
            ),
        ],
    }
    index = CandidateRecallIndex(manifest, project_id="p1", release_id="r1", max_candidates=1)
    rows = index.recall("订单终端")
    assert len(rows) == 1
    assert rows[0]["table_fqn"] == TABLE
    assert rows[0]["evidence_source"] in {"b_column_name", "b_column_comment"}
    assert rows[0]["exclusion_reason"] == "missing_unique_grain"
    assert {e["exclusion_reason"] for e in index.exclusions} == {"quarantined", "not_queryable"}
    assert "hidden" not in str(index.exclusions)
    assert index.recall("订单终端") == rows
    assert (
        select_verified_recall_candidate(
            rows,
            selected_candidate_id=rows[0]["candidate_id"],
            dual_verified=False,
            independent_evidence=False,
        )["status"]
        == "pending_verification"
    )


def test_binding_need_keeps_missing_and_ambiguous_states_distinct():
    statement = dict(statement_type="definition", target="订单终端", assertion="订单终端需要查询")
    assert classify_binding_need(dict(statement, statement_type="process")) == "not_required"
    assert classify_binding_need(statement) == "missing_physical_declaration"
    assert (
        classify_binding_need(
            statement, recall_candidates=[{"candidate_id": "a"}, {"candidate_id": "b"}]
        )
        == "ambiguous_candidates"
    )
    assert (
        classify_binding_need(
            statement, recall_candidates=[{"candidate_id": "a", "exclusion_reason": "不可查询"}]
        )
        == "missing_b_metadata"
    )
    assert (
        classify_binding_need(statement, existing_c_bindings=[{"term": "订单终端"}])
        == "existing_synonym_binding"
    )
    assert classify_binding_need(statement, bound_refs=["b"]) == "bound"
    assert (
        classify_binding_need(statement, existing_c_bindings=[{"ref": "b"}], bound_refs=["b"])
        == "reused"
    )
    assert classify_binding_need(statement, has_explicit_mapping=True) == "missing_b_metadata"
    assert classify_binding_need(dict(statement, assertion="指下单设备。")) == "not_required"
    assert classify_binding_need(dict(statement_type="dimension")) == "missing_physical_declaration"


def recall_manifest():
    columns = [
        dict(name=name, comment="订单终端", data_type="string")
        for name in ("os", "client", "app", "device")
    ]
    node = MANIFEST["graph"][0]
    payload = dict(
        node["payload"], columns=columns, grain_candidates=["os"], partition_columns=["app"]
    )
    return dict(project_id="p", release_id="r", graph=[dict(node, payload=payload)])


def select(rows, *, dual=True, independent=True, index=0):
    return select_verified_recall_candidate(
        rows,
        selected_candidate_id=rows[index]["candidate_id"],
        dual_verified=dual,
        independent_evidence=independent,
    )["candidate"]


@pytest.mark.parametrize("text", ["无需查询或绑定", "不用于取数"])
def test_negative_binding_language_is_explanatory(text):
    statement = dict(statement_type="definition", assertion=text)
    assert classify_binding_need(statement) == "not_required"
    statement["assertion"] = "需要查询但无需绑定。"
    assert classify_binding_need(statement) == "missing_physical_declaration"
    statement["assertion"] = f"{text}，但需要查询订单。"
    assert classify_binding_need(statement) == "missing_physical_declaration"


@pytest.mark.parametrize(
    "change",
    [
        dict(logical_field="reservations.client", binding_ref="binding:b"),
        dict(logical_field="reservations.client"),
        dict(binding_ref="binding:b"),
        dict(model="rail"),
        dict(dataset="reservations"),
    ],
)
def test_distinct_logical_bindings_remain_ambiguous_after_truncation(change):
    hint = dict(
        term="设备",
        table_fqn=TABLE,
        physical_column="os",
        logical_field="orders.platform",
        binding_ref="binding:a",
        model="air",
        dataset="orders",
    )
    bindings = [hint, dict(hint, **change)]
    for limit in (1, 2):
        rows = CandidateRecallIndex(
            recall_manifest(), existing_c_bindings=bindings, max_candidates=limit
        ).recall("设备")
        assert len(rows) == limit and all(r["has_alternative"] for r in rows)
        assert select(rows) is None
    assert len({r["candidate_id"] for r in rows}) == 2
    assert {r["logical_field"] for r in rows} == {b["logical_field"] for b in bindings}


def test_candidate_id_tracks_full_frozen_manifest_and_external_release():
    manifest = recall_manifest()
    del manifest["release_id"]
    manifest.update(b_version="snapshot", manifest_sha256="b-only", c_commit="base")
    other = dict(manifest, c_commit="next")
    first = CandidateIndex(manifest).recall_index.recall("client")[0]
    second = CandidateIndex(other).recall_index.recall("client")[0]
    assert first["candidate_id"] != second["candidate_id"]
    assert (
        select_verified_recall_candidate(
            [second],
            selected_candidate_id=first["candidate_id"],
            dual_verified=True,
            independent_evidence=True,
        )["status"]
        == "pending_verification"
    )

    def candidate(release, digest):
        index = CandidateIndex(manifest, project_id="p", release_id=release, manifest_digest=digest)
        return index.recall_index.recall("client")[0]["candidate_id"]

    assert len({candidate("r", "a"), candidate("r", "b"), candidate("s", "a")}) == 3


def test_existing_binding_filter_resolves_only_its_own_dataset_alias():
    manifest = recall_manifest()
    manifest["b_version"] = "snapshot"
    manifest["graph"][0]["payload"]["columns"].append(dict(name="paid_cny"))
    manifest["graph"].extend(
        [
            dict(zone="C", kind="concept", id="concept:a", payload=dict(display_name="设备")),
            dict(
                zone="C",
                kind="binding",
                id="binding:a",
                sql_eligible=True,
                payload=dict(
                    concept_ref="concept:a",
                    fields=["orders.os_type"],
                    model="air_order",
                    dataset="air_order.orders",
                    filter_predicate="pay_amount > 0",
                ),
            ),
            dict(
                zone="C",
                kind="dataset",
                id="dataset:air_order.orders",
                payload=dict(model="air_order", name="orders", source=TABLE, table_ref=TABLE),
            ),
            dict(
                zone="C",
                kind="field",
                id="field:air_order.orders.pay_amount",
                payload=dict(name="pay_amount", column="paid_cny", expression=dict(sql="paid_cny")),
            ),
        ]
    )
    manifest["evidence"] = {
        "binding:a": dict(
            status="valid", sql_eligible=True, batch_id="snapshot", table_ref=TABLE, column="os"
        )
    }
    rows = CandidateRecallIndex(manifest).recall("设备")
    assert select(rows) == rows[0] and rows[0]["required_condition"] == "pay_amount > 0"
    manifest["graph"][-1]["id"] = "field:other.orders.pay_amount"
    assert (
        CandidateRecallIndex(manifest).recall("设备")[0]["exclusion_reason"]
        == "unverified_condition"
    )


def test_frozen_graph_binding_and_confirmed_synonym_require_live_b_proof():
    manifest = recall_manifest()
    manifest["b_version"] = "snapshot"
    manifest["graph"].extend(
        [
            dict(
                zone="C",
                kind="concept",
                id="concept:a",
                payload=dict(display_name="设备", synonyms=["终端"]),
            ),
            dict(
                zone="C",
                kind="binding",
                id="binding:a",
                sql_eligible=True,
                payload=dict(
                    concept_ref="concept:a", fields=["orders.os_type"], role_alias="buyer"
                ),
            ),
        ]
    )
    manifest["evidence"] = {
        "binding:a": dict(
            status="valid", sql_eligible=True, batch_id="snapshot", table_ref=TABLE, column="os"
        )
    }
    index = CandidateRecallIndex(manifest)
    assert index.recall("设备")[0]["evidence_source"] == "existing_c_binding"
    alias = index.recall("终端")[0]
    assert alias["logical_field"] == "orders.os_type" and alias["role_alias"] == "buyer"
    assert alias["evidence_source"] == "confirmed_alias"
    manifest["quarantine"] = {"table:" + TABLE: ["scope"]}
    assert not CandidateRecallIndex(manifest).recall("设备")


def test_extended_explicit_evidence_keeps_role_and_ordered_columns():
    candidate = dict(
        CANDIDATE, proposed_columns=["client_os", "order_no"], proposed_role_alias="buyer"
    )
    manifest = recall_manifest()
    manifest["graph"][0]["payload"]["columns"] = [dict(name="order_no"), dict(name="client_os")]
    result = read([candidate], manifest=manifest, text=SOURCE + "order_no，角色 buyer。")
    assert result["physical_candidates"] == [
        dict(
            MAPPING,
            proposed_columns=["client_os", "order_no"],
            proposed_role_alias="buyer",
            b_column_verified=True,
        )
    ]
    assert read([candidate], manifest=manifest)["physical_candidates"] == [
        {"physical_mapping_blocked": True}
    ]


def test_recall_priorities_scope_cache_and_truncated_ambiguity():
    manifest = recall_manifest()
    node = manifest["graph"][0]
    for scope in (dict(project_id="foreign"), dict(release_id="old")):
        manifest["graph"].insert(
            0, dict(node, **scope, payload=dict(node["payload"], table_fqn="hive.other.secret"))
        )
    hint = dict(term="订单终端", table_fqn=TABLE, physical_column="os")
    index = CandidateRecallIndex(
        manifest,
        existing_c_bindings=[dict(hint, project_id="foreign", physical_column="app"), hint],
        confirmed_aliases=[dict(hint, physical_column="device")],
        trusted_lineage=[dict(hint, physical_column="client")],
        max_candidates=4,
    )
    rows = index.recall("订单终端")
    assert [r["evidence_source"] for r in rows] == [
        "existing_c_binding",
        "confirmed_alias",
        "trusted_lineage",
        "b_column_comment",
    ]
    assert {r["table_fqn"] for r in rows} == {TABLE}
    assert "secret" not in str(index.exclusions)
    assert select(rows) is None and select(index.recall("订单终端", max_candidates=1)) is None
    assert (
        len(CandidateRecallIndex(manifest, max_candidates=1).recall("订单终端", max_candidates=50))
        == 1
    )
    rows[0]["grain"].clear()
    assert index.recall(" 订单终端 ")[0]["grain"] == ["os"]
    assert index.recall("") == []
    assert CandidateRecallIndex(manifest, project_id="other").recall("订单终端") == []


def test_single_comment_and_unverified_filter_cannot_prove_a_mapping():
    manifest = recall_manifest()
    manifest["graph"][0]["payload"]["columns"][0]["comment"] = "设备类型"
    (row,) = CandidateRecallIndex(manifest).recall("设备类型")
    assert row["evidence_source"] == "b_column_comment"
    assert select([row], independent=False) is None
    assert select([dict(row, physical_column="invented")]) is None
    hint = dict(
        term="设备类型", table_fqn=TABLE, physical_column="os", required_condition="missing > 0"
    )
    rows = CandidateRecallIndex(manifest, trusted_lineage=[hint]).recall("设备类型")
    assert rows[0]["exclusion_reason"] == "unverified_condition" and select(rows) is None


def test_recall_never_enters_physical_receipts_and_requires_all_checks():
    manifest = recall_manifest()
    index = CandidateRecallIndex(manifest)
    enriched = CandidateIndex(manifest, recall_index=index).enrich(MENTION, "订单终端需要查询")
    assert "physical_candidates" not in enriched
    assert enriched["recalled_candidates"] == index.recall("订单终端")
    rows = index.recall("CLIENT")
    assert rows[0]["evidence_source"] == "b_column_name"
    assert select(rows, dual=False) is None and select(rows, independent=False) is None
    assert select(rows) == rows[0]
    assert select([dict(candidate_id="invented")]) is None
    assert select([dict(rows[0], exclusion_reason="missing_unique_grain")]) is None
    manifest["graph"][0]["payload"]["partition_columns"] = ["missing"]
    assert select(CandidateRecallIndex(manifest).recall("client")) is None
