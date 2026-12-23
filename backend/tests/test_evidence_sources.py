"""Read S16 occurrences through real S04 publication and the S07 release seal."""

import pytest
from sqlalchemy.orm import Session
from test_document_snapshots import ZONE, confirm, publish_version, stage
from test_document_snapshots import kb as kb
from test_frozen_sources import publish
from test_zone_b_publication import warehouse as warehouse

from semantica_agent.core.errors import AppError
from semantica_agent.modules.distillation.frozen_sources import freeze_sources
from semantica_agent.modules.documents.snapshots import current_snapshot_ref


def scope(client):
    params = publish(client)
    return dict(
        engine=params["engine"],
        settings=params["settings"],
        frozen=freeze_sources(**params),
        user_id=params["user_id"],
    )


def read(params, target="有效订单", *, annotations=False):
    from semantica_agent.modules.distillation.evidence_sources import iter_sources

    return iter_sources(**params, target=target, semantic_annotations=annotations)


def test_keeps_each_original_occurrence_in_the_sealed_scope(kb):
    client, settings = kb
    first = publish_version(client, settings, "仅限当期")
    second = confirm(client, settings, stage(client, "仅限当期", filename="copy.md"))
    params = scope(client)
    rows = list(read(params))
    assert len(rows) == 2
    assert {anchor["version_id"] for _, anchor, _ in rows} == {
        first["version_id"],
        second["version_id"],
    }
    for mention, anchor, text in rows:
        assert text == "有效订单需已出票且非测试单。仅限当期\n详见规则。"
        assert mention["business_domain"] == "机票" and "matched_entity_ref" not in mention
        assert anchor == dict(
            project_id="proj_kb",
            version_id=mention["version_id"],
            doc_id=mention["doc_id"],
            parser_version=mention["parser_version"],
            section_id="sec_1",
            start_line=2,
            end_line=3,
            start_offset=None,
            end_offset=None,
        )
    assert not list(read(params, "订单"))
    with pytest.raises(AppError):
        list(read(params | {"frozen": params["frozen"] | {"manifest_digest": "altered"}}))


def test_two_column_field_source_is_tagged_with_its_frozen_header(kb):
    from test_document_migration import _FakeDualModelClient

    header = "| 字段 | 来源表 |"
    row = "| col_a | db.tbl_a |"

    class FieldSourceClient(_FakeDualModelClient):
        def generate_structured_candidates(self, **kwargs):
            result = super().generate_structured_candidates(**kwargs)
            result["mentions"][0].update(
                start_line=5,
                end_line=5,
                normalized_term="col_a",
                summary_claim=row,
                triage_category="SKIP_DISTILL",
                mention_role="note",
                statement_type="skip",
                unresolved_terms=[],
            )
            return result

    client, settings = kb
    client.app.state.zone_a_migration_client = FieldSourceClient()
    publish_version(client, settings, f"\n{header}\n| --- | --- |\n{row}")
    (item,) = read(scope(client), "col_a", annotations=True)
    mention, _, text = item
    assert text == row
    assert mention["_source_kind"] == "FIELD_SOURCE"
    assert mention["_table_header"] == header


@pytest.mark.parametrize(
    "title",
    ["样本额(暂)", "特殊样本", "样本有效净额", "样本有效退回利润", "非ABC指标", "有效样本额"],
)
def test_wave5_frozen_title_variant_and_anti_pattern_context(kb, title):
    from test_document_migration import _FakeDualModelClient

    rows = [
        f"# 口径变体：{title}",
        "- variant_id: `001`",
        f"- 业务指标名: `{title}`",
        f"- 指标组: `{title}`",
        f"# 指标：{title}",
        "| 项目 | 口径 |",
        "|---|---|",
        "| 物理字段 | `col_a` |",
        f"| {title} | 见[样本](sample.md) |",
        "| 错误做法 | 正确做法 |",
        "|---|---|",
        "| 取平均 | 先汇总再相除 |",
    ]

    class Client(_FakeDualModelClient):
        def generate_structured_candidates(self, **kwargs):
            mentions = []
            for row in kwargs["lines"]:
                n = row["line_no"]
                if n in (6, 7, 10, 11):
                    continue
                kind, role, category = {
                    9: ("reference", "context", "SCENARIO_CONTEXT"),
                    12: ("boundary", "boundary_patch", "DEFINITIONAL"),
                }.get(n, ("skip", "note", "SKIP_DISTILL"))
                mentions.append(
                    dict(
                        section_id=row["section_id"],
                        start_line=n,
                        end_line=n,
                        normalized_term=title,
                        statement_type=kind,
                        mention_role=role,
                        triage_category=category,
                        summary_claim=row["text"],
                        business_domain="样本",
                        applicable_scope=title,
                        unresolved_terms=[],
                    )
                )
            return dict(
                mentions=mentions,
                candidates=[
                    dict(
                        term=title,
                        section_id=m["section_id"],
                        start_line=m["start_line"],
                        end_line=m["end_line"],
                        summary=m["summary_claim"],
                    )
                    for m in mentions
                ],
                pending_verification_items=[],
            )

    client, settings = kb
    client.app.state.zone_a_migration_client = Client()
    body = "\n".join(rows).encode()
    item = client.post(
        ZONE + "/documents", files=[("files", ("sample.md", body, "text/markdown"))]
    ).json()["data"]["items"][0]
    task = client.post(f"{ZONE}/migration-tasks/{item['task_id']}/run").json()["data"]
    assert task["status"] == "migrating", task
    confirm(client, settings, task)
    params = scope(client)
    items = {
        anchor["start_line"]: mention
        for mention, anchor, _ in read(params, title, annotations=True)
    }
    assert set(items) == {1, 2, 3, 4, 5, 8, 9, 12}
    for n in (1, 2, 3, 4, 5, 8, 9):
        assert items[n]["_source_titles"] == [title]
    assert all(items[n]["_source_kind"] == "VARIANT_BOILERPLATE" for n in (1, 2, 3, 4))
    assert items[5]["_source_kind"] == "OVERVIEW_BOILERPLATE"
    assert items[8]["_source_kind"] == "FIELD_SOURCE"
    assert items[12]["_table_header"] == rows[9]


@pytest.mark.parametrize("title", ["有效时段", "有效至", "有效期内", "有效状态"])
def test_wave5_frozen_field_excludes_temporal_titles(kb, title):
    from test_document_migration import _FakeDualModelClient

    row = "| 物理字段 | `col_a` |"

    class Client(_FakeDualModelClient):
        def generate_structured_candidates(self, **kwargs):
            result = super().generate_structured_candidates(**kwargs)
            result["mentions"][0].update(
                section_id=kwargs["lines"][-1]["section_id"],
                start_line=4,
                end_line=4,
                normalized_term="样本",
                summary_claim=row,
                triage_category="SKIP_DISTILL",
                mention_role="note",
                statement_type="skip",
                applicable_scope="",
                unresolved_terms=[],
            )
            return result

    client, settings = kb
    client.app.state.zone_a_migration_client = Client()
    body = f"# 口径变体：{title}\n| 项目 | 口径 |\n|---|---|\n{row}".encode()
    item = client.post(
        ZONE + "/documents", files=[("files", ("sample.md", body, "text/markdown"))]
    ).json()["data"]["items"][0]
    task = client.post(f"{ZONE}/migration-tasks/{item['task_id']}/run").json()["data"]
    assert task["status"] == "migrating", task
    confirm(client, settings, task)
    ((mention, _, _),) = read(scope(client), "样本", annotations=True)
    assert mention["_source_kind"] == "FIELD_SOURCE"
    assert mention["_source_titles"] is None


def test_s04_variant_boilerplate_and_corroborated_special_scope_survive_s16(kb):
    from test_document_migration import _FakeDualModelClient

    from semantica_agent.modules.distillation import evidence_ledger

    md = (
        "# 指标：特殊样本\n"
        "| 项目 | 口径 |\n"
        "| --- | --- |\n"
        "| 物理字段 | `col_a` |\n"
        "## 筛选值分布（多值组合 = 口径不固定，编排器需验证）\n"
        "## 来源（查询次数累计，消歧③频率排序数据源）\n"
        "| 维度 | 可拆 | 来源 | 限制 |\n"
        "| --- | --- | --- | --- |\n"
        "见[结构](a.md)\n"
        "| 特殊样本 | 使用[结构](../detail.md)中的占比规则 |\n"
    )
    skip_rows = [
        (4, "| 物理字段 | `col_a` |", "特殊样本"),
        (5, "## 筛选值分布（多值组合 = 口径不固定，编排器需验证）", "指标变体"),
        (6, "## 来源（查询次数累计，消歧③频率排序数据源）", "指标变体"),
        (7, "| 维度 | 可拆 | 来源 | 限制 |", "指标变体"),
    ]
    ref_rows = [
        (9, "见[结构](a.md)", "特殊样本"),
        (10, "| 特殊样本 | 使用[结构](../detail.md)中的占比规则 |", "特殊样本"),
    ]

    class VariantClient(_FakeDualModelClient):
        def generate_structured_candidates(self, **kwargs):
            section_by_line = {row["line_no"]: row["section_id"] for row in kwargs["lines"]}
            return {
                "candidates": [
                    {
                        "term": "特殊样本",
                        "section_id": section_by_line[ln],
                        "start_line": ln,
                        "end_line": ln,
                        "summary": txt,
                    }
                    for ln, txt, _ in (*skip_rows, *ref_rows)
                ],
                "mentions": [
                    *[
                        {
                            "section_id": section_by_line[ln],
                            "start_line": ln,
                            "end_line": ln,
                            "normalized_term": "特殊样本",
                            "triage_category": "SKIP_DISTILL",
                            "mention_role": "note",
                            "statement_type": "skip",
                            "summary_claim": txt,
                            "business_domain": "交易域",
                            "applicable_scope": scope_text,
                            "effective_from": None,
                            "effective_to": None,
                            "unresolved_terms": [],
                        }
                        for ln, txt, scope_text in skip_rows
                    ],
                    *[
                        {
                            "section_id": section_by_line[ln],
                            "start_line": ln,
                            "end_line": ln,
                            "normalized_term": "特殊样本",
                            "triage_category": "SCENARIO_CONTEXT",
                            "mention_role": "context",
                            "statement_type": "reference",
                            "summary_claim": txt,
                            "business_domain": "交易域",
                            "applicable_scope": scope_text,
                            "effective_from": None,
                            "effective_to": None,
                            "unresolved_terms": [],
                        }
                        for ln, txt, scope_text in ref_rows
                    ],
                ],
                "pending_verification_items": [],
            }

    client, settings = kb
    client.app.state.zone_a_migration_client = VariantClient()
    resp = client.post(
        ZONE + "/documents",
        files=[("files", ("variant_special.md", md.encode(), "text/markdown"))],
    )
    item = resp.json()["data"]["items"][0]
    task = client.post(f"{ZONE}/migration-tasks/{item['task_id']}/run").json()["data"]
    assert task["status"] == "migrating" and task["stage"] == "staged_candidate"
    confirm(client, settings, task)
    params = scope(client)
    groups = evidence_ledger.gather_many(
        params["engine"],
        params["settings"],
        user_id=params["user_id"],
        frozen=params["frozen"],
        targets=["特殊样本"],
    )
    items = list(groups["特殊样本"].values())
    excluded = [entry for entry in items if entry.status == "EXCLUDED"]
    pending_refs = [entry for entry in items if entry.status == "PENDING"]
    assert len(excluded) == 4 and len(pending_refs) == 2

    from semantica_agent.modules.distillation import semantic_extract, semantic_pipeline

    run = evidence_ledger.discover(**params, target="特殊样本", task_id="task_r2")
    pending_payload = [
        dict(
            id=entry.fingerprint,
            anchor=entry.anchor,
            mentions=entry.mentions,
        )
        for entry in pending_refs
    ]
    sources = list(
        semantic_pipeline._pending(
            params["engine"], params["settings"], run, params["user_id"], pending_payload
        )
    )
    assert len(sources) == 2 and all(s.get("source_titles") == ["特殊样本"] for s in sources)
    claims = [
        {
            "id": f"r{idx}",
            "source_id": s["id"],
            "quote": s["text"],
            "rule": {
                "target": "特殊样本",
                "business_domain": "交易域",
                "applicable_scope": "特殊样本",
                "statement_type": "reference",
                "assertion": s["text"],
            },
        }
        for idx, s in enumerate(sources, 1)
    ]
    answer = {
        "core_definitions": claims,
        "formulas_and_grains": [],
        "filters_and_exclusions": [],
        "exceptions_and_boundaries": [],
        "intra_batch_conflicts": [],
        "unresolved_subterms": [],
        "source_coverage": [{"source_id": c["source_id"], "rule_ids": [c["id"]]} for c in claims],
    }
    rules, pending = semantic_extract.validate_extract("特殊样本", sources, answer)
    assert not pending and all(len(rules[s["id"]]) == 1 for s in sources)

    from semantica_agent.modules.documents.migrator import audit_dual_model_outputs

    offset_lines = [
        {"line_no": 1, "section_id": "sec_1", "text": "# 指标：特殊样本"},
        {"line_no": 2, "section_id": "sec_1", "text": "见[结构](a.md)。"},
    ]
    offset_mention = {
        "section_id": "sec_1",
        "start_line": 2,
        "end_line": 2,
        "start_offset": 0,
        "end_offset": 11,
        "normalized_term": "特殊样本",
        "triage_category": "SCENARIO_CONTEXT",
        "mention_role": "context",
        "statement_type": "reference",
        "summary_claim": "见[结构](a.md)",
        "business_domain": "交易域",
        "applicable_scope": "特殊样本",
        "effective_from": None,
        "effective_to": None,
        "unresolved_terms": [],
    }
    audited = audit_dual_model_outputs(
        project_id="proj_kb",
        project_type="knowledge_only",
        doc_id="doc_r2",
        version_id="ver_r2",
        content_sha256="sha_r2",
        parser_version="zone_a_parser_v2",
        normalized_text="\n".join(row["text"] for row in offset_lines),
        lines=offset_lines,
        sections=[{"section_id": "sec_1", "title": "特殊样本", "start_line": 1, "level": 1}],
        parser_warnings=[],
        generated_payload={
            "candidates": [],
            "mentions": [offset_mention],
            "pending_verification_items": [],
        },
        verification_payload={
            "status": "ok",
            "verified_mentions": [offset_mention],
            "verification_diffs": [],
            "pending_verification_items": [],
        },
    )
    assert "RESTRICTED_STATEMENT" in {d["code"] for d in audited["verification_diffs"]}


def test_offsets_reconstruct_exact_unicode_line(kb):
    from test_document_batches import Batches

    from semantica_agent.request_budget import ModelBudget

    client, settings = kb
    settings.platform_model_budgets["qwen-max"] = ModelBudget(window=8192, output=1024, margin=512)

    class OffsetBatches(Batches):
        def generate_structured_candidates(self, **kwargs):
            result = super().generate_structured_candidates(**kwargs)
            if "非测试单" in kwargs["lines"][-1]["text"]:
                result["mentions"][0].update(
                    normalized_term="有效订单", summary_claim="有效订单需已出票且非测试单"
                )
                result["candidates"][0].update(
                    term="有效订单", summary="有效订单需已出票且非测试单"
                )
            return result

    client.app.state.zone_a_migration_client = OffsetBatches()
    long = "订单" * 1600
    publish_version(client, settings, "\n" + long)
    rows = list(read(scope(client), "订单"))
    parts = [(a, t) for _, a, t in rows if a["start_line"] == 3]
    assert len(parts) > 1
    assert "".join(text for _, text in parts) == long
    for anchor, text in parts:
        assert text == long[anchor["start_offset"] : anchor["end_offset"]]


def test_detail_and_enumeration_reject_changed_version(kb):
    from semantica_agent.modules.distillation.evidence_sources import reauthorize

    client, settings = kb
    publish_version(client, settings)
    params = scope(client)
    publish_version(client, settings, "新稿不可见")
    with Session(params["engine"]) as db, pytest.raises(AppError) as err:
        reauthorize(db, user_id=params["user_id"], frozen=params["frozen"])
    assert err.value.code == "A_EVIDENCE_STALE"
    with pytest.raises(AppError) as err:
        list(read(params))
    assert err.value.code == "A_EVIDENCE_STALE" and "新稿" not in str(err.value)

    with Session(params["engine"]) as db, pytest.raises(AppError):
        swapped = params["frozen"] | {"a_snapshot_ref": current_snapshot_ref(db, "proj_kb")}
        reauthorize(db, user_id=params["user_id"], frozen=swapped)


def test_withdraw_and_restore_mid_stream_invalidates_detail(kb):
    from semantica_agent.modules.distillation.evidence_sources import reauthorize

    client, settings = kb
    publish_version(client, settings)
    confirm(client, settings, stage(client, filename="second.md"))
    params = scope(client)
    stream = read(params)
    _, anchor, _ = next(stream)
    url = ZONE + "/documents/" + anchor["doc_id"] + "/flags"
    assert client.patch(url, json={"is_deprecated": True}).is_success
    with pytest.raises(AppError) as err:
        next(stream)
    assert err.value.code == "A_EVIDENCE_STALE"
    for restored in (False, True):
        if restored:
            assert client.patch(url, json={"is_deprecated": False}).is_success
        with Session(params["engine"]) as db, pytest.raises(AppError) as err:
            reauthorize(db, user_id=params["user_id"], frozen=params["frozen"])
        assert err.value.code == "A_EVIDENCE_STALE"


def test_rechecks_each_required_permission_between_occurrences(kb):
    import json
    from datetime import UTC, datetime

    from semantica_agent.modules.iam.models import IamRole, IamUser
    from semantica_agent.modules.projects.models import ProjectMember

    client, settings = kb
    publish_version(client, settings)
    confirm(client, settings, stage(client, filename="second.md"))
    params = scope(client)
    streams = [read(params) for _ in range(3)]
    for stream in streams:
        next(stream)
    required = {"distill:manage", "knowledge:assets", "ask:chat"}

    with Session(params["engine"]) as db:
        uid = params["user_id"]
        db.get(IamUser, uid).role_id = "maintainer"
        now = datetime.now(UTC)
        db.merge(
            ProjectMember(
                project_id="proj_kb",
                user_id=uid,
                role_id="maintainer",
                created_at=now,
                updated_at=now,
            )
        )
        db.commit()
    for stream, perm in zip(streams, sorted(required), strict=True):
        with Session(params["engine"]) as db:
            db.get(IamRole, "maintainer").permissions_json = json.dumps(sorted(required - {perm}))
            db.commit()
        with pytest.raises(AppError) as err:
            next(stream)
        assert err.value.status_code == 403


def test_missing_original_fails_closed(kb):
    client, settings = kb
    publish_version(client, settings)
    params = scope(client)
    root = settings.resolved_zone_a_snapshot_root
    root.rename(root.with_name("offline"))
    with pytest.raises(AppError) as err:
        list(read(params))
    assert err.value.code == "DOC_VERSION_NOT_FOUND"


def test_version_change_between_mentions_invalidates_next_anchor(kb):
    from semantica_agent.modules.projects.models import Project

    client, settings = kb
    publish_version(client, settings)
    confirm(client, settings, stage(client, filename="second.md"))
    params = scope(client)
    stream = read(params)
    next(stream)
    with Session(params["engine"]) as db:
        db.get(Project, "proj_kb").git_head = "a" * 40
        db.commit()
    with pytest.raises(AppError) as err:
        next(stream)
    assert err.value.code == "A_EVIDENCE_STALE"


def test_warehouse_detail_rechecks_live_b_scope(warehouse):
    from native_adp_helpers import prepare

    from semantica_agent.modules.distillation.evidence_sources import reauthorize
    from semantica_agent.modules.warehouse.models import DtbPullConfig

    prepare(warehouse)
    params = publish(warehouse[0], "proj_dw")
    frozen = freeze_sources(**params)
    settings = params["settings"]
    args = dict(user_id=params["user_id"], frozen=frozen)
    with Session(params["engine"]) as db:
        with pytest.raises(AppError):
            reauthorize(db, **args)
        reauthorize(db, settings=settings, **args)
        other = settings.model_copy(update={"dtb_gateway_env": 89})
        with pytest.raises(AppError) as err:
            reauthorize(db, settings=other, **args)
        assert err.value.code == "A_EVIDENCE_STALE"
        cfg = db.get(DtbPullConfig, "proj_dw")
        cfg.catalog_whitelist_json = '["hive.air_dw"]'
        db.flush()
        with pytest.raises(AppError) as err:
            reauthorize(db, settings=settings, **args)
        assert err.value.code == "A_EVIDENCE_STALE"
        db.rollback()
        db.get(DtbPullConfig, "proj_dw").approved_scope_hash = None
        db.commit()
    with Session(params["engine"]) as db, pytest.raises(AppError) as err:
        reauthorize(db, settings=settings, **args)
    assert err.value.code == "A_EVIDENCE_STALE"


def test_knowledge_only_detail_does_not_consult_the_warehouse(kb, monkeypatch):
    from semantica_agent.modules.distillation import evidence_sources

    client, settings = kb
    publish_version(client, settings)
    params = scope(client)

    def forbidden(*args, **kwargs):
        pytest.fail("纯知识项目访问了数仓")

    monkeypatch.setattr(evidence_sources, "latest_success", forbidden)
    with Session(params["engine"]) as db:
        evidence_sources.reauthorize(db, user_id=params["user_id"], frozen=params["frozen"])
    assert list(read(params))
