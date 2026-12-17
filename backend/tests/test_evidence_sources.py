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


def read(params, target="有效订单"):
    from semantica_agent.modules.distillation.evidence_sources import iter_sources

    return iter_sources(**params, target=target)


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


def test_offsets_reconstruct_exact_unicode_line(kb):
    from test_document_batches import Batches

    from semantica_agent.request_budget import ModelBudget

    client, settings = kb
    settings.platform_model_budgets["qwen-max"] = ModelBudget(window=5500, output=1024, margin=512)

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
