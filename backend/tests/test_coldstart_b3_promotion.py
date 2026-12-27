"""Wave 3. Exercise the real release store, restricted roles and public approval APIs."""

import json
from copy import deepcopy
from datetime import UTC, datetime

import pytest
from native_adp_helpers import (
    JOBS,
    MAPPING,
    MODEL,
    ONTOLOGY,
    REVIEW,
    ZONE,
    build_release,
    commit_adp,
    data,
)
from sqlalchemy import select, text
from test_build_diff import _next
from test_build_incremental import execute
from test_cli_business_confirmation import BUSINESS, decide
from test_cli_physical_confirmation import ARGS, approve, items
from test_distillation_scans import window
from test_grain_declarations import URL, _confirm, _read
from test_grain_declarations import sandbox_pg as sandbox_pg
from test_native_scenarios_pending import GMV, RATE, files, pending, root, tree
from test_pg_store import pg_warehouse as pg_warehouse
from test_postgres_projects import pytestmark as real_pg
from test_query_business_target import cli_query
from test_query_business_target import queries as queries

from semantica_agent.modules.builds import indexes
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.semantics.asset_operations import (
    EnsureLogicalField,
    PromotePendingMetric,
)


@pytest.fixture
def warehouse(pg_warehouse):
    return pg_warehouse


@real_pg
@pytest.mark.parametrize(
    "drift", ["permission", "batch", "scope", "a_snapshot", "c_commit", "release"]
)
def test_coldstart_waiting_for_project_lock(warehouse, drift, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from time import monotonic

    from semantica_agent.modules.builds.models import Build
    from semantica_agent.modules.iam.models import IamUser
    from semantica_agent.modules.jobs.models import BackgroundJob
    from semantica_agent.modules.warehouse.models import DtbPullBatch
    from semantica_agent.modules.warehouse.publication import latest_success

    client, gateway, factory, _ = warehouse
    first = _next(warehouse)["b_version"]
    if drift == "batch":
        # Stage a second real, imported batch. Keep the first batch and its event
        # intact: checking only the original event cannot detect this race.
        gateway.tables_rows[0]["column_comment"] = "新批次"
        second = _next(warehouse)["b_version"]
        with factory.begin() as db:
            db.get(DtbPullBatch, second).status = "running"
    url = JOBS.removesuffix("/jobs") + "/coldstart"
    with ThreadPoolExecutor(max_workers=1) as pool:

        def start_waiter(db):
            nonlocal jobs, future
            jobs = set(db.scalars(select(BackgroundJob.job_id)))
            if future is None:
                future = pool.submit(client.post, url)
            else:
                proceed.set()
            deadline = monotonic() + 25
            while not db.scalar(
                text(
                    "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE NOT granted "
                    "AND pg_backend_pid() = ANY(pg_blocking_pids(pid)))"
                )
            ):
                assert not future.done() and monotonic() < deadline, (
                    "R0 did not wait for project lock"
                )

        jobs = future = None
        if drift in ("c_commit", "release"):
            from threading import Event

            from semantica_agent.modules.builds import usecases as builds
            from semantica_agent.modules.builds import worker
            from semantica_agent.modules.semantics import usecases

            ready, proceed = Event(), Event()
            lock = builds.lock_project

            def await_commit(db, pid):
                ready.set()
                assert proceed.wait(25)
                return lock(db, pid)

            monkeypatch.setattr(builds, "lock_project", await_commit)
            future = pool.submit(client.post, url)
            assert ready.wait(25)
            monkeypatch.setattr(builds, "lock_project", lock)
            module, hook = (
                (worker, "complete_covered") if drift == "release" else (usecases, "_apply_files")
            )
            original = getattr(module, hook)

            def interleave(db, *args, **kwargs):
                start_waiter(db)
                return original(db, *args, **kwargs)

            monkeypatch.setattr(module, hook, interleave)
            if drift == "release":
                released = build_release(client)
            else:
                ontology = tree()[ONTOLOGY]
                root(ontology).clear()
                root(ontology)["schema_version"] = 1
                commit = commit_adp(client, files({ONTOLOGY: ontology}))
                # Only the approved C commit owns a new S07 event.
                jobs.add(commit["build_job_id"])
        else:
            with factory.begin() as db:
                project = db.get(Project, "proj_dw", with_for_update=True)
                start_waiter(db)
                if drift == "permission":
                    db.get(IamUser, project.created_by).role_id = "user"
                elif drift == "scope":
                    from semantica_agent.modules.warehouse.models import DtbPullConfig

                    db.get(DtbPullConfig, "proj_dw").approved_scope_hash = None
                elif drift == "batch":
                    assert latest_success(db, "proj_dw").batch_id == first
                    db.get(DtbPullBatch, second).status = "succeeded"
                else:
                    from semantica_agent.modules.documents.models import ZoneASnapshotEvent

                    db.add(
                        ZoneASnapshotEvent(
                            project_id="proj_dw",
                            doc_id="doc",
                            version_id="v1",
                            kind="published",
                            snapshot_sha256="a" * 64,
                            created_at=datetime.now(UTC),
                        )
                    )
        response = future.result(timeout=25)
    assert response.status_code == (403 if drift == "permission" else 409), response.text
    if drift != "permission":
        expected = {"scope": "BUILD_SCOPE_CHANGED", "release": "BUILD_BASE_CHANGED"}
        assert response.json()["code"] == expected.get(drift, "COLDSTART_NOT_READY"), response.text
    with factory() as db:
        assert list(db.scalars(select(Build.release_id))) == (
            [released] if drift == "release" else []
        )
        assert set(db.scalars(select(BackgroundJob.job_id))) == jobs


@real_pg
def test_b1_restores_revoked_declaration_only_for_new_release(warehouse):
    from native_adp_helpers import native_files
    from test_build_rollback import _rollback_url
    from test_grain_declarations import _empty, _revoke

    from semantica_agent.modules.builds.impacts import entries

    client, uid, item = _empty(warehouse)
    _, gateway, factory, _ = warehouse
    (declaration,) = _confirm(client, item)
    commit_adp(client, native_files())
    old = build_release(client)
    initial = _read(client, uid)
    assert initial["evidence"][GMV]["sql_eligible"]
    _revoke(client, item, declaration["declaration_id"])
    assert not _read(client, uid)["evidence"][GMV]["sql_eligible"]
    with factory() as db:
        (cause_id,) = [
            k
            for k, row in entries(db, initial).items()
            if row["ref"] == GMV and row["cause_code"] == "grain_proof"
        ]
    for column in gateway.tables_rows:
        column["grain"] = ["order_no"]
    batch = _next(warehouse)["b_version"]
    new = build_release(client)
    current = _read(client, uid)
    assert current["b_version"] == batch != initial["b_version"]
    assert current["evidence"][GMV]["sql_eligible"], current["quarantine"]
    proof = current["grain_proofs"][item["table_fqn"]]
    assert proof["source"] == "verified_b1" and not proof["declaration_id"]
    assert GMV in proof["affected_refs"] and current["evidence"][GMV]["sql_eligible"]
    assert current["recovery_proofs"][cause_id]["basis"] == proof["grain_digest"]
    assert len(proof["grain_digest"]) == 64
    rollback = data(client.post(_rollback_url(old, JOBS), json=dict(expected_release_id=new)))
    assert GMV in rollback["disabled"]
    assert not _read(client, uid)["evidence"][GMV]["sql_eligible"]


@real_pg
def test_b1_restores_unmodeled_table_disable_after_first_modeling(warehouse):
    from native_adp_helpers import native_files
    from test_build_rollback import _rollback_url
    from test_grain_declarations import _empty, _revoke

    from semantica_agent.modules.builds.impacts import entries

    client, uid, item = _empty(warehouse)
    _, gateway, factory, _ = warehouse
    table_ref = "table:" + item["table_fqn"]
    (declaration,) = _confirm(client, item)
    # Publish R1 while table is still unmodeled (affected_refs == ["table:<fqn>"]).
    old = build_release(client)
    initial = _read(client, uid)
    assert initial["grain_proofs"][item["table_fqn"]]["affected_refs"] == [table_ref]
    _revoke(client, item, declaration["declaration_id"])
    with factory() as db:
        (cause_id,) = [
            k
            for k, row in entries(db, initial).items()
            if row["ref"] == table_ref and row["cause_code"] == "grain_proof"
        ]
    # Next batch adds formal B1 grain AND first models the table with native_files().
    for column in gateway.tables_rows:
        column["grain"] = ["order_no"]
    _next(warehouse)
    commit_adp(client, native_files())
    new = build_release(client)
    current = _read(client, uid)
    proof = current["grain_proofs"][item["table_fqn"]]
    assert proof["source"] == "verified_b1" and table_ref not in proof["affected_refs"]
    assert current["recovery_proofs"][cause_id]["basis"] == proof["grain_digest"]
    assert any(n["id"] == table_ref for n in current["graph"])
    assert current["evidence"][GMV]["sql_eligible"]
    rollback = data(client.post(_rollback_url(old, JOBS), json=dict(expected_release_id=new)))
    assert table_ref in rollback["disabled"]


@real_pg
def test_unknown_recovered_by_reviewed_zone_b_and_legacy_physical(warehouse):
    from native_adp_helpers import native_files, prepare

    from semantica_agent.modules.builds.impacts import cause, entries
    from semantica_agent.modules.builds.models import RuntimeDisable
    from semantica_agent.modules.builds.policy import baseline

    client, gateway, factory, _ = warehouse
    prepare(warehouse)
    commit_adp(client, native_files())
    release = build_release(client)
    table = "hive.air_dw.eligible_orders"
    original_task = deepcopy(gateway.tasks_rows)
    gateway.tasks_rows[0].update(
        output_table_name=table, task_src=f"INSERT OVERWRITE TABLE {table} SELECT (a, FROM"
    )
    _next(warehouse)
    with factory.begin() as db:
        view = baseline(db, "proj_dw", release)
        rows = entries(db, view)
        unknown = next(
            r for r in rows.values() if r["ref"] == GMV and r["reason"] == "B 区依赖范围未知"
        )
        assert unknown["cause_code"] == "unknown"
        # Simulate an upgrade from the persisted pre-split physical format.
        record = db.scalar(select(RuntimeDisable).filter_by(ref=GMV))
        legacy = {}
        for code, reason in [
            ("b1_type_drift", "client_os 类型不兼容"),
            ("b2_lineage_changed", "B2 血缘变化"),
            ("b3_transform_changed", "B3 加工变化"),
            ("unknown", "旧原因未分类"),
            ("grain_proof", "粒度变化"),
        ]:
            legacy[code] = cause(
                view, GMV, "physical", code, "B 区待重验 · " + table + " · " + reason
            )
        record.reasons = json.dumps([*json.loads(record.reasons), *legacy.values()])
    gateway.tasks_rows = original_task
    batch = _next(warehouse)["b_version"]
    with factory() as db:
        rows = entries(db, view)
        for code, r in legacy.items():
            assert rows[r["id"]]["cause_code"] == code
    docs = tree()
    model = docs[MODEL]
    model["description"] = "人工逐项核对上游任务、字段与粒度"
    anchors = [
        dict(
            evidence_id=r["id"],
            target_ref=r["ref"],
            scope=r["cause_code"],
            source_type="zone_b",
            version_id=batch,
            excerpt="核对批次后确认依赖范围和口径不变",
        )
        for r in rows.values()
        if view["evidence"].get(r["ref"], {}).get("file_path") == MODEL
    ]
    proposal = data(
        client.post(
            REVIEW + "/proposals",
            json=dict(
                title="人工核对 B 区", files=files({MODEL: model}, "update"), evidence_items=anchors
            ),
        )
    )
    pid = proposal["proposal_id"]
    data(
        client.post(
            f"{REVIEW}/items/{pid}/decide",
            json=dict(
                action="approve",
                expected_revision=1,
                expected_manifest_sha256=proposal["manifest_sha256"],
                expected_evidence_sha256=proposal["evidence_sha256"],
            ),
        )
    )
    data(client.post(ZONE + "/commits", json=dict(proposal_id=pid, revision=1)))
    current = build_release(client)
    with factory() as db:
        published = baseline(db, "proj_dw", current)
        for r in [unknown, *legacy.values()]:
            assert published["recovery_proofs"][r["id"]]["basis"] == proposal["evidence_sha256"]


@real_pg
def test_raw_yaml_promotion_is_denied_and_ancestor_needs_proof(warehouse):
    from native_adp_helpers import prepare
    from test_native_scenarios_pending import PROFIT, YOY

    from semantica_agent.modules.builds.policy import assess, baseline
    from semantica_agent.modules.semantics.promotions import upstream_verified

    client, _, factory, _ = warehouse
    client.app.state.settings = client.app.state.settings.model_copy(
        update={"distillation_require_manual_approval": True}
    )
    prepare(warehouse)
    docs = tree()
    # Publish real A and B from a native model. C remains pending and depends on B.
    root(docs[ONTOLOGY])["pending_metrics"].pop(1)
    derived = deepcopy(docs[MODEL]["datasets"][0]["metrics"][0])
    derived.update(name="rate", display_name="利润率", expression=dict(sql="AGG(orders.gmv)"))
    derived["nonportable_extensions"][0]["data"].update(ref=RATE, depends_on_metrics=[GMV])
    docs[MODEL]["metrics"] = [derived]
    commit_adp(client, files(docs))
    release = build_release(client)
    operation = PromotePendingMetric(
        ontology_file_path=ONTOLOGY,
        semantic_model_file_path=MODEL,
        ref=YOY,
        target_scope="derived",
        metric_name="yoy",
        expression={"sql": "AGG(orders.gmv)"},
        depends_on_metrics=[RATE],
    )
    plan = data(
        client.post(
            REVIEW + "/promotions/plan",
            json=dict(operation=operation.model_dump(exclude_unset=True), meaning={}),
        )
    )
    assert "UPSTREAM_PROMOTION_UNVERIFIED" in plan["blockers"]
    with factory() as db:
        published = baseline(db, "proj_dw", release)
        assert all(published["evidence"][r]["sql_eligible"] for r in (GMV, RATE))
        chain = deepcopy(published)
        chain["evidence"][GMV]["payload"]["depends_on_metrics"] = [RATE]
        assert not upstream_verified(db, chain, [RATE], set())
        # Even a valid approved native file cannot cover a pending-to-formal transition
        # for which its revision never had a verified promotion fact.
        prior = deepcopy(published)
        node = next(n for n in prior["graph"] if n["id"] == GMV)
        node.update(kind="pending_metric", payload=pending(GMV, "成交金额", "汇总支付金额", []))
        with pytest.raises(ValueError, match="转正"):
            assess(db, db.get(Project, "proj_dw"), prior, deepcopy(published), "full", False)
    root(docs[ONTOLOGY])["pending_metrics"].pop(0)
    ds = docs[MODEL]["datasets"][0]
    metric = deepcopy(ds["metrics"][0])
    metric.update(name="profit", display_name="利润", expression=dict(sql="MAX(pay_amount)"))
    metric["nonportable_extensions"][0]["data"]["ref"] = PROFIT
    ds["metrics"].append(metric)
    proposal = data(
        client.post(
            REVIEW + "/proposals",
            json=dict(
                title="绕过转正计划", files=files({p: docs[p] for p in (ONTOLOGY, MODEL)}, "update")
            ),
        )
    )
    response = client.post(
        f"{REVIEW}/items/{proposal['proposal_id']}/decide",
        json=dict(
            action="approve",
            expected_revision=1,
            expected_manifest_sha256=proposal["manifest_sha256"],
            expected_evidence_sha256=proposal["evidence_sha256"],
        ),
    )
    assert response.status_code == 409 and response.json()["code"] == "PROMOTION_UNVERIFIED", (
        response.text
    )
    assert data(client.get(JOBS))["current"]["release_id"] == release


def promotion_request(ref, name, formula, sql, deps=()):
    op = PromotePendingMetric(
        ontology_file_path=ONTOLOGY,
        semantic_model_file_path=MODEL,
        ref=ref,
        target_scope="derived" if deps else "dataset",
        dataset_name=None if deps else "orders",
        metric_name=name,
        expression={"sql": sql},
        depends_on_metrics=list(deps),
        unit="元",
        required_filters=[],
    )
    na = dict(status="not_applicable", reason="无额外限制")
    meaning = dict(
        entity=MODEL if deps else "orders",
        scope="订单",
        business_formula=formula,
        time_window=na,
        effective_from=na,
        effective_to=na,
        exceptions=[],
        null_handling="忽略空值",
        rounding=na,
        precision=na,
    )
    return dict(operation=op.model_dump(exclude_unset=True), meaning=meaning)


@pytest.fixture
def reviewed_amounts(warehouse):
    from native_adp_helpers import prepare
    from test_native_scenarios_pending import PROFIT

    client, gateway, _, _ = warehouse
    prepare(warehouse)
    gateway.tables_rows.append(dict(gateway.tables_rows[1], column_name="refund_cny", seq_no=4))
    _next(warehouse)
    docs = tree()
    ds = docs[MODEL]["datasets"][0]
    ds["metrics"] = []
    ds["fields"][1]["name"] = "amount"
    concept = deepcopy(docs[ONTOLOGY]["ontology"][0])
    concept.update(concept="PaidAmount", extends=["Integer"], description="支付金额")
    concept["annotations"]["semantica"].update(ref="concept:air__paid", display_name="支付金额")
    docs[ONTOLOGY]["ontology"].append(concept)
    docs[MAPPING]["concept_mappings"].append(
        dict(concept="PaidAmount", object_mappings=[dict(expression="orders.amount")])
    )
    docs[MAPPING]["nonportable_extensions"][0]["data"]["bindings"].append(
        dict(ref="binding:air__paid", concept_ref="concept:air__paid", fields=["orders.amount"])
    )
    ds["fields"].append(
        dict(name="refund", display_name="退回金额", expression=dict(sql="refund_cny"))
    )
    definitions = root(docs[ONTOLOGY])["pending_metrics"]
    definitions[0].update(business_formula="汇总退回金额")
    definitions[1].update(business_formula="支付金额除以退回金额", depends_on_metrics=[GMV, PROFIT])
    definitions.extend(
        [
            pending(GMV, "成交金额", "汇总支付金额", []),
            pending("metric:air__net", "净额", "汇总支付金额（排除退款）", []),
            pending("metric:air__notest", "无测试额", "汇总支付金额（不计测试单）", []),
            pending("metric:air__okonly", "成功额", "汇总支付金额（只算成功订单）", []),
            pending("metric:air__lessfee", "扣费额", "汇总支付金额（减去手续费）", []),
            pending(
                "metric:air__ratio_ok",
                "成功比率",
                "支付金额除以退回金额仅看成功订单",
                [GMV, PROFIT],
            ),
            pending(
                "metric:air__ratio_pct",
                "百分比率",
                "支付金额除以退回金额再乘100",
                [GMV, PROFIT],
            ),
            pending(
                "metric:air__ratio_fee",
                "扣费比率",
                "支付金额除以退回金额后减手续费",
                [GMV, PROFIT],
            ),
            pending(
                "metric:air__ratio_chain",
                "三元比率",
                "支付金额除以退回金额除以订单数",
                [GMV, PROFIT],
            ),
        ]
    )
    for definition in definitions:
        definition.update(unit="元", scope="订单")
    commit_adp(client, files(docs))
    build_release(client)
    return warehouse


@real_pg
def test_reject_unreviewed_amount_and_missing_exclusion_over_http(reviewed_amounts):
    from test_native_scenarios_pending import PROFIT

    client = reviewed_amounts[0]
    endpoint = REVIEW + "/promotions"
    wrong = promotion_request(GMV, "gmv", "汇总支付金额", "SUM(amount)")
    wrong["setup"] = [
        EnsureLogicalField(
            file_path=MODEL, dataset_name="orders", field_name="amount", column="refund_cny"
        ).model_dump(exclude_unset=True)
    ]
    injected = promotion_request(GMV, "gmv", "汇总支付金额", "SUM(new_amount)")
    injected["setup"] = [dict(wrong["setup"][0], field_name="new_amount", display_name="支付金额")]
    other = promotion_request(GMV, "gmv", "汇总支付金额", "SUM(refund)")
    excluded = promotion_request(
        "metric:air__net", "net", "汇总支付金额（排除退款）", "SUM(amount)"
    )
    notest = promotion_request(
        "metric:air__notest", "notest", "汇总支付金额（不计测试单）", "SUM(amount)"
    )
    okonly = promotion_request(
        "metric:air__okonly", "okonly", "汇总支付金额（只算成功订单）", "SUM(amount)"
    )
    lessfee = promotion_request(
        "metric:air__lessfee", "lessfee", "汇总支付金额（减去手续费）", "SUM(amount)"
    )
    ratio_ok = promotion_request(
        "metric:air__ratio_ok",
        "ratio_ok",
        "支付金额除以退回金额仅看成功订单",
        "AGG(orders.gmv) / AGG(orders.profit)",
        [GMV, PROFIT],
    )
    ratio_pct = promotion_request(
        "metric:air__ratio_pct",
        "ratio_pct",
        "支付金额除以退回金额再乘100",
        "AGG(orders.gmv) / AGG(orders.profit)",
        [GMV, PROFIT],
    )
    ratio_fee = promotion_request(
        "metric:air__ratio_fee",
        "ratio_fee",
        "支付金额除以退回金额后减手续费",
        "AGG(orders.gmv) / AGG(orders.profit)",
        [GMV, PROFIT],
    )
    ratio_chain = promotion_request(
        "metric:air__ratio_chain",
        "ratio_chain",
        "支付金额除以退回金额除以订单数",
        "AGG(orders.gmv) / AGG(orders.profit)",
        [GMV, PROFIT],
    )
    for request, checks in [
        (other, ["formula_equivalence"]),
        (wrong, ["formula_equivalence"]),
        (injected, ["formula_equivalence"]),
        (excluded, ["required_filters_equivalence", "exceptions_equivalence"]),
        (notest, ["required_filters_equivalence", "exceptions_equivalence"]),
        (okonly, ["required_filters_equivalence", "exceptions_equivalence"]),
        (
            lessfee,
            ["formula_equivalence", "required_filters_equivalence", "exceptions_equivalence"],
        ),
        (ratio_ok, ["required_filters_equivalence", "exceptions_equivalence"]),
        (
            ratio_pct,
            ["formula_equivalence", "required_filters_equivalence", "exceptions_equivalence"],
        ),
        (
            ratio_fee,
            ["formula_equivalence", "required_filters_equivalence", "exceptions_equivalence"],
        ),
        (
            ratio_chain,
            ["formula_equivalence", "required_filters_equivalence", "exceptions_equivalence"],
        ),
    ]:
        plan = data(client.post(endpoint + "/plan", json=request))
        for key in checks:
            assert plan["equivalence_checks"][key]["status"] == "unverified", plan
            assert not plan["equivalence_checks"][key]["passed"]
        assert not plan["ready"]
        result = client.post(endpoint, json=request)
        assert result.status_code == 409 and result.json()["code"] == "PROMOTION_UNVERIFIED"


@real_pg
def test_recursive_promotion_rechecks_unchanged_sql_after_field_remap(reviewed_amounts):
    from test_native_scenarios_pending import PROFIT, YOY

    from semantica_agent.modules.builds.policy import baseline
    from semantica_agent.modules.semantics.promotions import upstream_verified

    client, _, factory, _ = reviewed_amounts
    endpoint = REVIEW + "/promotions"
    for request in [
        promotion_request(GMV, "gmv", "汇总支付金额", "SUM(amount)"),
        promotion_request(PROFIT, "profit", "汇总退回金额", "SUM(refund)"),
        promotion_request(
            RATE,
            "rate",
            "支付金额除以退回金额",
            "AGG(orders.gmv) / AGG(orders.profit)",
            [GMV, PROFIT],
        ),
    ]:
        plan = data(client.post(endpoint + "/plan", json=request))
        assert plan["ready"], plan["blockers"]
        proposal = data(client.post(endpoint, json=request))
        pid = proposal["proposal_id"]
        data(
            client.post(
                f"{REVIEW}/items/{pid}/decide",
                json=dict(
                    action="approve",
                    expected_revision=1,
                    expected_manifest_sha256=proposal["manifest_sha256"],
                    expected_evidence_sha256=proposal["evidence_sha256"],
                ),
            )
        )
        data(client.post(ZONE + "/commits", json=dict(proposal_id=pid, revision=1)))
        release = build_release(client)
    downstream = promotion_request(YOY, "yoy", "利润率与去年同期对比", "AGG(orders.gmv)", [RATE])

    def blockers():
        return data(client.post(endpoint + "/plan", json=downstream))["blockers"]

    assert "UPSTREAM_PROMOTION_UNVERIFIED" not in blockers()
    with factory() as db:
        before = baseline(db, "proj_dw", release)
        assert upstream_verified(db, before, [RATE], set())
        from semantica_agent.modules.warehouse.models import ZoneBTableSnapshot

        snapshot = db.scalar(
            select(ZoneBTableSnapshot).filter_by(
                project_id="proj_dw",
                batch_id=before["b_version"],
                table_fqn="hive.air_dw.eligible_orders",
            )
        )
        snapshot.b3_etl_sql += " -- changed"
        db.flush()
        assert not upstream_verified(db, before, [RATE], set())
        db.rollback()
    model = next(f["structured_doc"] for f in proposal["files"] if f["file_path"] == MODEL)
    model["datasets"][0]["fields"][1]["expression"]["sql"] = "refund_cny"
    commit_adp(client, files({MODEL: model}, "update"))
    new = build_release(client)
    with factory() as db:
        after = baseline(db, "proj_dw", new)
        assert (
            after["asset_reviews"][GMV]["definition_sha256"]
            == before["asset_reviews"][GMV]["definition_sha256"]
        )
        assert after["evidence"][GMV]["payload"]["expression"]["sql"] == "SUM(amount)"
        assert all(after["evidence"][ref]["sql_eligible"] for ref in (GMV, RATE))
        # Isolate the binding check even when review attribution retains the old facts.
        retained = dict(after, asset_reviews=before["asset_reviews"])
        assert not upstream_verified(db, retained, [RATE], set())
    assert "UPSTREAM_PROMOTION_UNVERIFIED" in blockers()
    rejection = client.post(endpoint, json=downstream)
    assert rejection.status_code == 409 and "UPSTREAM_PROMOTION_UNVERIFIED" in rejection.text


@real_pg
def test_e2e_04_coldstart(warehouse, queries, monkeypatch):
    client, gateway, factory, _ = warehouse
    gateway.tables_rows = [
        dict(
            gateway.tables_rows[0],
            table_name="eligible_orders",
            grain=[],
            column_name=col,
            data_type="BIGINT" if col == "paid_cny" else "STRING",
            seq_no=i,
        )
        for i, col in enumerate(("order_no", "paid_cny", "client_os"), 1)
    ]
    gateway.tables_rows.append(
        dict(
            gateway.tables_rows[1],
            table_id=961,
            table_name="tmp_restricted",
            query_policy="lineage_only",
            seq_no=1,
        )
    )
    gateway.tasks_rows[0].update(
        output_table_name="hive.air_dw.eligible_orders",
        task_src="INSERT INTO hive.air_dw.eligible_orders SELECT order_no, paid_cny, "
        "client_os FROM hive.air_dw.tmp_restricted;",
    )
    _next(warehouse)
    row = next(
        r for r in data(client.get(URL))["items"] if r["table_fqn"].endswith("eligible_orders")
    )
    item = {k: row[k] for k in ("batch_id", "scope_hash", "schema_core_hash", "table_fqn")}
    item["columns"] = ["order_no"]
    with factory() as db:
        uid = db.get(Project, "proj_dw").created_by
        assert int(db.scalar(text("SHOW server_version_num"))) >= 120000
        assert set(db.scalars(text("SELECT extname FROM pg_extension"))) >= {"vector", "pg_trgm"}
    url = JOBS.removesuffix("/jobs") + "/coldstart"
    job = data(client.post(url))
    assert job["mode"] == "full"
    execute(client, job["job_id"])
    view = _read(client, uid)
    assert (view["a_version"], view["c_commit"]) == ("a_snap_empty", "empty_tree")
    assert view["b_version"] == item["batch_id"]
    assert [n["id"] for n in view["graph"]] == ["table:" + item["table_fqn"]]
    assert view["chunks"] and not view["evidence"]
    assert client.post(url).status_code == 409
    scan = assert_history(client, item["table_fqn"])
    from semantica_agent.modules.distillation.evolution_models import ColdstartSqlTemplate

    with factory() as db:
        assert db.scalar(select(ColdstartSqlTemplate)) is None
    gateway.tables_rows[0]["column_comment"] = "新一批订单号"
    _next(warehouse)
    build_release(client)
    row = next(r for r in data(client.get(URL))["items"] if r["table_fqn"] == item["table_fqn"])
    assert row["batch_id"] != item["batch_id"]
    item.update({key: row[key] for key in ("batch_id", "scope_hash", "schema_core_hash")})
    assert scan()["deduplicated"] == 1
    (template,) = data(client.get(REVIEW + "/coldstart/templates"))["items"]
    assert template["frequency"] == 2 and template["b_batch_id"] == item["batch_id"]
    docs = tree()
    ds = docs[MODEL]["datasets"][0]
    metric = ds["metrics"][0]
    formula = "汇总支付金额"
    original = dict(pending(GMV, metric["display_name"], formula, []), unit="元", scope="订单")
    root(docs[ONTOLOGY])["pending_metrics"].append(original)
    commit_adp(client, files({ONTOLOGY: docs[ONTOLOGY]}))
    build_release(client)
    assert any(
        n["id"] == GMV and n["kind"] == "pending_metric" for n in _read(client, uid)["graph"]
    )
    (grain,) = _confirm(client, item)
    build_release(client)
    assert (
        _read(client, uid)["grain_proofs"][item["table_fqn"]]["declaration_id"]
        == grain["declaration_id"]
    )
    ds["metrics"] = []
    ds["fields"][1]["display_name"] = "支付金额"
    commit_adp(client, files({MODEL: docs[MODEL], MAPPING: docs[MAPPING]}))
    build_release(client)
    op = PromotePendingMetric(
        ontology_file_path=ONTOLOGY,
        semantic_model_file_path=MODEL,
        ref=GMV,
        target_scope="dataset",
        dataset_name="orders",
        metric_name="gmv",
        expression=metric["expression"],
        description=metric["description"],
        ai_context=metric["ai_context"],
        unit="元",
    )
    na = dict(status="not_applicable", reason="已审定义不限时段，按源字段精度计算，无额外舍入")
    facts = dict(
        entity="orders",
        time_window=na,
        effective_from=na,
        effective_to=na,
        exceptions=[],
        null_handling="忽略空值",
        rounding=na,
        precision=na,
    )
    proof = dict(
        **facts,
        expression=metric["expression"],
        bindings={f["name"]: ds["source"] + "." + f["expression"]["sql"] for f in ds["fields"]},
        required_filters=[],
    )
    meaning = dict(**facts, scope="订单", business_formula=formula)
    endpoint = REVIEW + "/promotions"
    payload = dict(
        operation=op.model_dump(exclude_unset=True),
        setup=[],
        proof=proof,
        meaning=meaning,
    )

    def preview(**changes):
        return data(client.post(endpoint + "/plan", json={**payload, **changes}))

    forged = {"sql": "MAX(pay_amount)"}
    blank = dict.fromkeys(facts)
    blocked = preview(
        operation=dict(payload["operation"], expression=forged),
        proof=dict(blank, expression=forged),
        meaning=dict(meaning, **blank),
    )
    assert "formula_equivalence" in blocked["blockers"]
    assert blocked["equivalence_checks"]["null_and_rounding_semantics"]["status"] == "unverified"
    assert not preview(meaning=dict(meaning, rounding="向下取整"))["ready"]
    assert not preview(meaning=dict(meaning, precision={"status": "not_applicable"}))["ready"]
    assert not preview(meaning=dict(meaning, time_window=None))["ready"]
    downstream = dict(
        payload["operation"],
        ref=RATE,
        target_scope="derived",
        dataset_name=None,
        depends_on_metrics=["metric:air__profit", GMV],
    )
    assert "UPSTREAM_PROMOTION_UNVERIFIED" in preview(operation=downstream, setup=[])["blockers"]
    from semantica_agent.modules.warehouse.models import ZoneBTableSnapshot

    with factory.begin() as db:
        snapshot = db.scalar(
            select(ZoneBTableSnapshot).filter_by(
                batch_id=item["batch_id"], table_fqn=item["table_fqn"]
            )
        )
        sql = snapshot.b3_etl_sql
        assert sql.strip()
        snapshot.b3_etl_sql = ""
    assert "B3_TRANSFORM_UNVERIFIED" in preview()["blockers"]
    assert data(client.get(REVIEW + "/coldstart/templates"))["items"][0]["b3_evidence_unavailable"]
    with factory.begin() as db:
        db.scalar(
            select(ZoneBTableSnapshot).filter_by(
                batch_id=item["batch_id"], table_fqn=item["table_fqn"]
            )
        ).b3_etl_sql = sql
    plan = preview()
    assert plan["ready"], plan
    assert plan["equivalence_checks"]["time_window_and_validity"]["fields"]["time_window"] == na
    assert len(plan["equivalence_checks"]) == 8 and all(
        c["status"] == "verified" for c in plan["equivalence_checks"].values()
    )
    proposal = data(client.post(endpoint, json=payload))
    path = f"{REVIEW}/items/{proposal['proposal_id']}"
    detail = data(client.get(path))
    (promoted,) = [r for r in detail["semantic_diffs"] if r["change"] == "promoted"]
    assert promoted["ref"] == GMV and len(promoted["equivalence_checks"]) == 8
    assert {
        c["name"] for c in promoted["equivalence_checks"].values() if c["passed"] and c["detail"]
    } == set(plan["equivalence_checks"])
    fact = next(f for f in detail["semantic_diff_facts"]["items"] if f["change"] == "promoted")
    assert len(fact["proof_source_sha256"]) == len(fact["candidate_expression_sha256"]) == 64
    data(
        client.post(
            path + "/decide",
            json=dict(
                action="approve",
                expected_revision=1,
                expected_manifest_sha256=detail["manifest_sha256"],
                expected_evidence_sha256=detail["evidence_sha256"],
            ),
        )
    )
    data(client.post(ZONE + "/commits", json=dict(proposal_id=proposal["proposal_id"], revision=1)))
    build_release(client)
    final = _read(client, uid)
    assert final["evidence"][GMV]["sql_eligible"]
    from test_native_scenarios_pending import PROFIT

    from semantica_agent.modules.semantics.promotions import upstream_verified

    with factory() as db:
        assert upstream_verified(db, final, [GMV], set())
        # C depends on a verified B. An executable ancestor A without a frozen
        # equivalence proof must prevent C from relying on B's local checks.
        chain = deepcopy(final)
        chain["evidence"][GMV]["payload"]["depends_on_metrics"] = [PROFIT]
        chain["evidence"][PROFIT] = dict(sql_eligible=True, payload={})
        assert not upstream_verified(db, chain, [GMV], set())
        assert not upstream_verified(db, chain, [GMV], {PROFIT})
    assert [n["kind"] for n in final["graph"] if n["id"] == GMV] == ["metric"]
    monkeypatch.setattr(
        indexes, "open_embedder", lambda *args: lambda texts: [[1, 2, 3] for _ in texts]
    )
    cli = cli_query(client, "GMV")
    result = cli("validate_sql", **ARGS)["structuredContent"]
    assert result["valid"] and result["target_refs"] == [GMV], result
    (card,) = items(client, BUSINESS)
    plan = data(decide(client, card))
    assert data(approve(client, plan))["confirmed"]
    result = cli("execute_query", **ARGS)["structuredContent"]
    assert result["target_refs"] == [GMV] and result["request_type"] == "business_metric"
    assert result["status"] == "succeeded" and result["preview_rows"] == [{"amount": "40"}]
    assert queries[1] == [plan["sql"]]
    assert_recovery_matrix(factory, final)
    gateway.tables_rows[1]["column_name"] = "paid_new"
    gateway.tables_rows[0]["data_type"] = "BIGINT"
    _next(warehouse)
    from semantica_agent.modules.builds.impacts import cause
    from semantica_agent.modules.builds.models import RuntimeDisable

    with factory.begin() as db:
        record = db.scalar(select(RuntimeDisable).filter_by(project_id="proj_dw", ref=GMV))
        causes = json.loads(record.reasons)
        missing = next(r for r in causes if r["cause_code"] == "b1_missing_column")
        legacy = cause(final, GMV, "physical", missing["trigger_evidence"], missing["reason"])
        record.reasons = json.dumps([legacy if r is missing else r for r in causes])
    report = data(client.get(JOBS, params={"cause_version": 2}))
    codes = {
        cause["cause_code"]
        for impact in report["impacts"]
        for cause in impact["causes"]
        if not cause["recovery_basis"]
    }
    assert {"b1_missing_column", "b1_type_drift"} <= codes
    assert not _read(client, uid)["evidence"][GMV]["sql_eligible"]
    row = next(r for r in data(client.get(URL))["items"] if r["table_fqn"] == item["table_fqn"])
    item.update({key: row[key] for key in ("batch_id", "scope_hash", "schema_core_hash")})
    assert _confirm(client, item)[0]["state"] == "CONFIRMED"
    model = next(f["structured_doc"] for f in detail["files"] if f["file_path"] == MODEL)
    model["datasets"][0]["fields"][1]["expression"]["sql"] = "paid_new"
    commit_adp(client, files({MODEL: model}, "update"))
    build_release(client)
    impacts = data(client.get(JOBS, params={"cause_version": 2}))["impacts"]
    metric = next(i for i in impacts if i["ref"] == GMV)
    assert metric["status"] == "quarantine"
    assert any(c["id"] == legacy["id"] and c["recovery_basis"] for c in metric["causes"])
    assert data(client.get(path))["delivery"]["eligibility"] == "blocked"
    assert {c["cause_code"] for c in metric["causes"] if not c["recovery_basis"]} == {
        "b1_type_drift"
    }
    assert not _read(client, uid)["evidence"][GMV]["sql_eligible"]
    repairs = {
        c["id"]: dict(
            evidence_id=c["id"],
            target_ref=c["ref"],
            scope=c["cause_code"],
            source_type="zone_b",
            version_id=item["batch_id"],
            excerpt="已逐项复核订单键类型及依赖",
        )
        for i in impacts
        for c in i["causes"]
        if c["cause_code"] == "b1_type_drift"
    }
    model["description"] = "订单号类型已复核"
    proposal = data(
        client.post(
            REVIEW + "/proposals",
            json=dict(
                title="复核类型",
                files=files({MODEL: model}, "update"),
                evidence_items=list(repairs.values()),
            ),
        )
    )
    pid = proposal["proposal_id"]
    data(
        client.post(
            f"{REVIEW}/items/{pid}/decide",
            json=dict(
                action="approve",
                expected_revision=1,
                expected_manifest_sha256=proposal["manifest_sha256"],
                expected_evidence_sha256=proposal["evidence_sha256"],
            ),
        )
    )
    data(client.post(ZONE + "/commits", json=dict(proposal_id=pid, revision=1)))
    build_release(client)
    assert _read(client, uid)["evidence"][GMV]["sql_eligible"]
    gateway.tasks_rows[0].update(
        output_table_name=item["table_fqn"],
        task_src=(
            f"INSERT OVERWRITE TABLE {item['table_fqn']} "
            "SELECT order_no, SUM(paid_cny) AS paid_new "
            "FROM hive.air_dw.tmp_restricted GROUP BY order_no;"
        ),
    )
    _next(warehouse)
    report = data(client.post(REVIEW + "/alignment/scan", json={}))
    damaged = next(i for i in report["items"] if i["target"] == "field:air_order.orders.pay_amount")
    assert {"b3_transform_changed", "b3_pre_aggregated"} <= set(damaged["reason_codes"])
    assert "禁止" in damaged["reason"] and "SUM(" not in str(damaged)


@pytest.mark.parametrize(
    "sql,aggregate,outputs,incomplete",
    [
        (
            "WITH t AS (SELECT k, SUM(x) AS total FROM s GROUP BY k) "
            "INSERT INTO db.d SELECT k, total AS amount FROM t",
            True,
            {"amount": "SUM"},
            False,
        ),
        (
            "CREATE TABLE db.d (paid BIGINT, refund BIGINT) AS "
            "SELECT AVG(x) AS refund, SUM(y) AS paid FROM s",
            True,
            {"paid": "AVG", "refund": "SUM"},
            False,
        ),
        ("INSERT INTO db.d (paid, PAID) SELECT SUM(x), SUM(y) FROM s", True, {}, True),
        ("INSERT INTO db.d (n) SELECT COUNT(*) FROM s", True, {"n": "COUNT"}, False),
        ("INSERT INTO db.d SELECT * FROM s WHERE x > (SELECT AVG(x) FROM s)", False, {}, True),
        (
            "INSERT INTO db.d SELECT k, t.total AS amount FROM "
            "(SELECT k, SUM(x) AS total FROM s GROUP BY k) t",
            True,
            {"amount": "SUM"},
            False,
        ),
        (
            "INSERT INTO db.d WITH t AS (SELECT SUM(x) AS total FROM s) SELECT * FROM t",
            True,
            {},
            True,
        ),
        (
            "WITH t AS (SELECT COUNT(DISTINCT x) AS n FROM s), u AS (SELECT t.n AS total FROM t) "
            "INSERT INTO db.d SELECT u.total AS amount FROM s JOIN u ON s.k=u.total",
            True,
            {"amount": "COUNT_DISTINCT"},
            False,
        ),
        (
            "INSERT INTO db.d SELECT total + 1 AS amount FROM (SELECT AVG(x) AS total FROM s) t",
            True,
            {"amount": "AVG"},
            True,
        ),
        ("INSERT INTO db.d SELECT x FROM s UNION ALL SELECT SUM(x) FROM s", True, {}, True),
    ],
)
def test_b3_output_scope(sql, aggregate, outputs, incomplete):
    from semantica_agent.modules.warehouse.lineage_features import extract_features

    result = extract_features(sql, target_table="db.d")
    assert result.is_pre_aggregated is aggregate
    assert result.incomplete is incomplete
    assert result.pre_aggregated_metrics == list(outputs)
    assert result.metric_functions == outputs


@pytest.mark.parametrize(
    "business,sql,origin,allowed",
    [
        ("汇总支付金额", "MAX(amount)", None, False),
        ("总计", "MIN(amount)", None, False),
        ("求和", "COUNT(amount)", None, False),
        ("COUNT", "SUM(amount)", None, False),
        ("平均金额", "AVG(amount)", None, True),
        ("比率", "SUM(amount)", None, False),
        ("汇总支付金额", "SUM(absent)", None, False),
        ("汇总支付金额", "SUM(amount)+1", None, False),
        ("汇总支付金额", "SUM(amount)", "SUM", True),
        ("计数", "SUM(amount)", "COUNT", True),
        ("平均金额", "amount", "AVG", True),
        ("平均金额", "AVG(amount)", "AVG", False),
        ("最大金额", "MAX(amount)", "MAX", False),
        ("最小金额", "MIN(amount)", "MIN", False),
        ("去重计数", "SUM(amount)", "COUNT_DISTINCT", False),
    ],
)
def test_verified_formula_uses_business_intent_and_column_origin(business, sql, origin, allowed):
    from semantica_agent.modules.semantics.promotions import formula_matches
    from semantica_agent.modules.warehouse.lineage_features import LineageFeatures

    features = LineageFeatures(
        is_pre_aggregated=bool(origin), metric_functions={"paid": origin} if origin else {}
    )
    candidate = dict(expression=dict(sql=sql), bindings={"amount": "db.t.paid"})
    assert formula_matches(dict(business_formula=business), candidate, features) is allowed
    if allowed and origin:
        features.where_predicates = ["gt(status, ?)"]
        assert not formula_matches(
            dict(business_formula=business),
            dict(candidate, required_filters=["status > 0"]),
            features,
        )


@pytest.mark.parametrize(
    "projection,column,outputs",
    [
        (
            "(paid, refund) SELECT AVG(x) AS refund, SUM(y) AS paid",
            "paid",
            {"paid": "AVG", "refund": "SUM"},
        ),
        ("(paid) SELECT SUM(x) AS paid, SUM(y) AS refund", "paid", None),
        ("(paid, refund) SELECT SUM(x) AS paid", "paid", None),
        ("(paid) SELECT *", "paid", None),
        ("(paid) SELECT s.*", "paid", None),
        ("SELECT SUM(x * 100) AS paid", "paid", None),
        ("SELECT SUM(CASE WHEN flag = 1 THEN x ELSE 0 END) AS amount", "amount", None),
        ("SELECT SUM(COALESCE(x, 0)) AS paid", "paid", None),
        ("SELECT SUM(CAST(x AS BIGINT)) AS paid", "paid", None),
    ],
)
def test_s05_target_and_aggregate_arguments(projection, column, outputs):
    from semantica_agent.modules.semantics.promotions import formula_matches
    from semantica_agent.modules.warehouse.lineage_features import extract_features
    from semantica_agent.modules.warehouse.lineage_parser import parse_sql_statement_static

    stmt = parse_sql_statement_static(
        statement_index=1,
        start_line=1,
        end_line=1,
        dialect="spark",
        extractor="spark_sql",
        raw_sql=f"INSERT INTO hive.db.d {projection} FROM hive.db.s",
    )
    assert stmt.parse_status == "parsed"
    features = extract_features(stmt.redacted_sql, target_table="hive.db.d")
    assert features.incomplete is (outputs is None)
    if outputs:
        assert features.metric_functions == outputs
    candidate = dict(expression="SUM(amount)", bindings={"amount": f"hive.db.d.{column}"})
    assert not formula_matches(dict(business_formula="汇总支付金额"), candidate, features)


def test_r3_b2_bare_select_star_and_mixed_column_origins():
    from semantica_agent.modules.semantics.promotions import formula_matches
    from semantica_agent.modules.warehouse.lineage_features import extract_features
    from semantica_agent.modules.warehouse.lineage_parser import (
        parse_sql_statement_static,
        render_task_sql,
    )

    candidate = dict(expression="SUM(amount)", bindings={"amount": "hive.db.d.paid"})
    # 1) Bare SELECT AVG(x) AS paid when task declares output table hive.db.d
    s1 = parse_sql_statement_static(
        statement_index=1,
        start_line=1,
        end_line=1,
        dialect="spark",
        extractor="spark_sql",
        raw_sql="SELECT AVG(x) AS paid FROM hive.db.s",
    )
    assert s1.parse_status == "parsed"
    rendered = render_task_sql(
        "t1",
        "1",
        [
            dict(
                source_system="dtb",
                source_project_name="dw",
                extractor="spark_sql",
                start_line=1,
                end_line=1,
                parse_status=s1.parse_status,
                redacted_sql=s1.redacted_sql,
            )
        ],
    )
    f1 = extract_features(
        rendered,
        target_table="hive.db.d",
        task_targets={("dtb:dw", "t1", "1"): {"hive.db.d"}},
    )
    assert f1.is_pre_aggregated and f1.metric_functions == {"paid": "AVG"}
    assert not formula_matches(dict(business_formula="汇总支付金额"), candidate, f1)
    # Bare SELECT when task target cannot be confirmed must fail closed (incomplete=True)
    f1_unknown = extract_features(
        rendered,
        target_table="hive.db.d",
        task_targets={("dtb:dw", "t1", "1"): set()},
    )
    assert f1_unknown.incomplete
    assert not formula_matches(dict(business_formula="汇总支付金额"), candidate, f1_unknown)
    # 2) INSERT without explicit target column list + SELECT * -> incomplete=True
    s2 = parse_sql_statement_static(
        statement_index=1,
        start_line=1,
        end_line=1,
        dialect="spark",
        extractor="spark_sql",
        raw_sql="INSERT INTO hive.db.d SELECT * FROM hive.db.s",
    )
    f2 = extract_features(s2.redacted_sql, target_table="hive.db.d")
    assert f2.incomplete
    assert not formula_matches(dict(business_formula="汇总支付金额"), candidate, f2)
    # 3) Same target column produced by both SUM(x) and plain column y -> incomplete=True
    f3 = extract_features(
        "INSERT INTO hive.db.d (paid) SELECT SUM(x) FROM hive.db.s;\n"
        "INSERT INTO hive.db.d (paid) SELECT y FROM hive.db.a;",
        target_table="hive.db.d",
    )
    assert f3.incomplete
    assert not formula_matches(dict(business_formula="汇总支付金额"), candidate, f3)
    f3_rev = extract_features(
        "INSERT INTO hive.db.d (paid) SELECT y FROM hive.db.a;\n"
        "INSERT INTO hive.db.d (paid) SELECT SUM(x) FROM hive.db.s;",
        target_table="hive.db.d",
    )
    assert f3_rev.incomplete
    assert not formula_matches(dict(business_formula="汇总支付金额"), candidate, f3_rev)
    # 4) Implicit-target INSERT mixed with explicit-target aggregated INSERT (both orders,
    #    with AND without B1 target_columns physical order)
    for sql_pair in (
        "INSERT INTO hive.db.d (paid) SELECT SUM(x) FROM hive.db.s;\n"
        "INSERT INTO hive.db.d SELECT y FROM hive.db.a;",
        "INSERT INTO hive.db.d SELECT y FROM hive.db.a;\n"
        "INSERT INTO hive.db.d (paid) SELECT SUM(x) FROM hive.db.s;",
        "INSERT INTO hive.db.d (paid) SELECT SUM(x) FROM hive.db.s;\n"
        "INSERT INTO hive.db.d SELECT 0 FROM hive.db.a;",
        "INSERT INTO hive.db.d SELECT 0 FROM hive.db.a;\n"
        "INSERT INTO hive.db.d (paid) SELECT SUM(x) FROM hive.db.s;",
    ):
        for cols in (None, ["paid"]):
            f4 = extract_features(sql_pair, target_table="hive.db.d", target_columns=cols)
            assert f4.incomplete, (sql_pair, cols, f4)
            assert not formula_matches(dict(business_formula="汇总支付金额"), candidate, f4)


@pytest.mark.parametrize(
    "scope",
    [
        "有效订单",
        "仅统计已支付订单",
        "订单（不包括测试单）",
        "orders without cancellations",
        "orders excluding test purchases",
    ],
)
def test_scope_condition_cannot_default_to_empty(scope):
    from semantica_agent.modules.semantics.promotions import (
        equivalence_checks,
        reviewed_expectations,
    )

    original = dict(business_formula="汇总支付金额", scope=scope)
    for reviewed in [original, dict(original, required_filters=[], exceptions=[])]:
        expected = reviewed_expectations(reviewed, "orders", {"amount": "db.d.paid"})
        checks = equivalence_checks(expected, dict(expected, required_filters=[], exceptions=[]))
        assert not checks["required_filters_equivalence"]["passed"]


def test_b3_static_features():
    from semantica_agent.modules.warehouse.lineage_features import extract_features

    sql = """INSERT OVERWRITE TABLE hive.dw.summary SELECT o.region,
    SUM(CASE WHEN o.status='secret_value' THEN o.amount ELSE 0 END) AS revenue,
    COUNT(DISTINCT o.id) AS orders FROM hive.dw.sales o JOIN hive.dw.city c ON o.city=c.id
    WHERE c.name='private' GROUP BY o.region HAVING SUM(o.amount)>9876"""
    features = extract_features(sql)
    assert features.feature_version == "b3-feat-v1"
    assert features.group_by_columns == ["o.region"]
    assert features.join_keys == ["o.city = c.id"]
    assert features.where_predicates and features.having_predicates and features.case_when_branches
    assert features.is_pre_aggregated and features.pre_aggregated_metrics == ["revenue", "orders"]
    assert features.aggregations[1] == dict(function="COUNT", columns=["o.id"], distinct=True)
    assert features.anti_double_agg_warnings
    assert not any(term in repr(features) for term in ("secret_value", "private", "9876"))
    assert not extract_features(sql, target_table="hive.dw.sales").is_pre_aggregated


def assert_history(client, table):
    root = "/api/v1/distillation/proj_dw/coldstart"
    query = f"SELECT SUM(paid_cny) AS hidden_alias FROM {table} WHERE client_os='canary'"

    def record(key, sql=query):
        return dict(
            source_id=key, occurred_at=datetime.now(UTC).isoformat(), dialect="Doris", sql=sql
        )

    body = dict(**window(), min_frequency=2, records=[record("private_source")])

    def scan(**kwargs):
        return data(client.post(root + "/scan", json={**body, **kwargs}))

    assert scan()["error_buckets"] == {"SQL_MAPPING_UNMAPPED_OR_AMBIGUOUS": 1}
    join = f"SELECT a.paid_cny FROM {table} a JOIN {table} b ON a.order_no=b.order_no"
    assert scan(records=[record("join", join)])["error_buckets"] == {"SQL_GRAIN_UNVERIFIED": 1}
    assert data(client.get(root + "/templates"))["total"] == 0
    invalid = dict(body["records"][0], dialect="bad_dialect")
    assert client.post(root + "/scan", json=dict(body, records=[invalid])).status_code == 422
    assert scan(mode="discovery", records=[invalid])["error_buckets"] == {
        "SQL_DIALECT_OR_SYNTAX_INVALID": 1
    }
    body["mode"] = "discovery"
    first = scan()
    assert first["failed"] == first["qualified"] == 0 and first["discovered"] == 1
    records = [
        record("private_source"),
        record("other", query.replace("canary", "second")),
        record("redacted", query.replace("canary", "<REDACTED:12345678>")),
        record("pii", query.replace("canary", "x@example.com")),
        record("unsafe", "DELETE FROM " + table),
        record("syntax", "SELECT FROM"),
        record("absent", query.replace(table, table + "x")),
        record("restricted", query.replace(table, "hive.air_dw.tmp_restricted")),
        record("column", query.replace("paid_cny", "no_such_column")),
        dict(record("late"), occurred_at=body["end"]),
    ]
    report = scan(records=records)
    assert report["error_buckets"] == {
        "SQL_OUT_OF_WINDOW_OR_DUPLICATE": 2,
        "SQL_SENSITIVE_OR_REDACTED": 2,
        "SQL_UNSAFE_OR_NON_READONLY": 1,
        "SQL_DIALECT_OR_SYNTAX_INVALID": 1,
        "SQL_TABLE_NOT_IN_B1": 1,
        "SQL_TABLE_QUARANTINED_OR_UNQUERYABLE": 1,
        "SQL_COLUMN_NOT_FOUND": 1,
    }
    assert report["qualified"] == 1 and report["discovered"] == 0
    assert report["queued"] == report["drafted"] == 0
    assert scan()["deduplicated"] == 1
    (template,) = data(client.get(root + "/templates"))["items"]
    assert template["frequency"] == template["distinct_source_count"] == 2
    assert template["tables"] == [table]
    for raw in ("canary", "hidden_alias", "private_source", "example.com", "SELECT"):
        assert raw not in json.dumps([template, report])
    return scan


def assert_recovery_matrix(factory, view):
    from semantica_agent.modules.builds.impacts import (
        active_blocks,
        cause,
        changes,
        publication_proofs,
        save,
    )
    from semantica_agent.modules.builds.models import Build
    from semantica_agent.modules.warehouse.grain import grain_reason

    (table,) = view["grain_proofs"]
    prefix = f"B 区待重验 · {table} · "
    loss = prefix + "缺列 paid_cny，原引用悬空"
    reasons = [
        loss,
        prefix + "client_os 类型不兼容",
        prefix + "B2 血缘变化，缺少等价证明",
        prefix + "B3 加工变化，缺少等价证明",
        "A 区已审依据失效 · " + GMV,
        "B 区依赖范围未知",
    ]
    delta = dict(disabled={GMV: reasons}, impact_known=False)
    rows = list(changes(view, view, delta))
    join_delta = dict(
        disabled={GMV: ["关联失效"]}, proof_failures={GMV: {GMV: "expired"}}, impact_known=True
    )
    rows.extend(changes(view, dict(view, quarantine=join_delta["disabled"]), join_delta))
    grain = cause(
        view, GMV, "grain_proof", grain_reason("proj_dw", view["grain_proofs"][table], GMV)
    )
    grain["table_fqn"] = table
    rows.append(grain)
    rows.append(cause(view, GMV, "business_conflict", "manual"))
    by_code = {i["cause_code"]: i for i in rows}
    assert set(by_code) == {
        "b1_missing_column",
        "b1_type_drift",
        "b2_lineage_changed",
        "b3_transform_changed",
        "grain_proof",
        "join_proof",
        "business_conflict",
        "source_withdrawn",
        "unknown",
    }
    with factory() as db:
        build = db.scalars(select(Build).filter_by(project_id="proj_dw", stage="published")).first()
        previous = deepcopy(view)
        save(db, build, {r["id"]: r for r in rows})
        db.flush()
        candidate = deepcopy(view)
        delta = dict(impact_known=True, disabled={})

        def verify(remaining):
            candidate.pop("recovery_proofs", None)
            publication_proofs(db, previous, candidate, delta, {GMV: {loss}})
            accepted = candidate.get("recovery_proofs", {})
            assert {k for k, r in by_code.items() if r["id"] not in accepted} == remaining
            assert (GMV in active_blocks(db, candidate, failures={})) == bool(remaining)

        remaining = set(by_code) - {"b1_missing_column"}
        verify(remaining)
        # Remapping and grain renewal cannot settle any independent review-only cause.
        candidate["grain_proofs"][table].update(declaration_id="new", grain_digest="renewed")
        remaining.remove("grain_proof")
        verify(remaining)
        candidate["evidence"][GMV]["payload"]["expression"] = {"sql": "SUM(pay_amount) + 1"}
        verify(remaining)


@pytest.mark.parametrize(
    ("key", "field", "bad"),
    [
        ("formula_equivalence", "expression", "COUNT(amount)"),
        ("unit_equivalence", "unit", "美元"),
        ("scope_equivalence", "entity", "票"),
        ("time_window_and_validity", "effective_to", "2026-01-01"),
        ("required_filters_equivalence", "required_filters", []),
        ("exceptions_equivalence", "exceptions", []),
        ("dependencies_equivalence", "depends_on_metrics", ["B", "A"]),
        ("null_and_rounding_semantics", "precision", 3),
    ],
)
def test_independent_equivalence(key, field, bad):
    from semantica_agent.modules.semantics.promotions import equivalence_checks

    original = dict(
        business_formula="合计",
        expression="SUM(amount)",
        bindings={"amount": "paid"},
        unit="元",
        scope="订单",
        entity="订单",
        effective_from=dict(status="not_applicable", reason="未限起始日期"),
        effective_to=dict(status="not_applicable", reason="未限终止日期"),
        required_filters=["有效"],
        exceptions=["退款"],
        depends_on_metrics=["A", "B"],
        null_handling="忽略",
        time_window="日",
        rounding=dict(status="not_applicable", reason="无需舍入"),
        precision=2,
    )
    checks = equivalence_checks(original, {**original, field: bad})
    assert [name for name, c in checks.items() if not c["passed"]] == [key]
    assert not equivalence_checks(original, original, pre_aggregated=True)["formula_equivalence"][
        "passed"
    ]
