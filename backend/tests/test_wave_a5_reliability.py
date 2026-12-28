import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

import pytest
from identity_helpers import seed_user_headers
from native_adp_helpers import native_files
from sqlalchemy import delete, event, select
from test_chat_choices import MAIN, SALES
from test_chat_choices_regressions import TABLE, decide
from test_chat_choices_regressions import snapshot as snapshot
from test_chat_sessions import API, KB, data
from test_chat_sessions import chat as chat
from test_query_mapping import check
from test_zone_b_publication import warehouse as warehouse

from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.chat.models import ChatSession
from semantica_agent.modules.distillation.models import DistillationProposal
from semantica_agent.modules.iam.models import AuthAuditLog, IamRole, IamUser
from semantica_agent.modules.projects.models import ProjectMember


@pytest.mark.parametrize("verb", ["拆解", "分组", "分析"])
def test_grouping_requires_bound_dimension(snapshot, verb):
    question = (
        f"请帮我查询最近7天（day_num 从 20261220 到 20261226）按航线类型{verb}的机票净销售额数据"
    )
    blocked, _ = decide(snapshot, question.replace("航线类型", "旅客星座"), "DAY_NUM")
    assert not blocked.can_generate_sql and blocked.reason == "缺少可验证的分组维度。"
    valid, _ = decide(snapshot, question, "DAY_NUM")
    assert valid.can_generate_sql and set(valid.selected_refs) == {MAIN, SALES}
    sql = (
        f"SELECT main_carrier, ROUND(SUM(net_sales_amt),2) FROM {TABLE} "
        "WHERE day_num BETWEEN '20261220' AND '20261226' GROUP BY main_carrier"
    )
    assert MAIN in check(snapshot[0].manifest, sql, *valid.selected_refs)


@pytest.mark.parametrize("verb", ["拆解", "分组", "分析"])
def test_explanation_precedes_grouping(snapshot, verb):
    result, _ = decide(snapshot, f"机票净销售额支持按哪些维度{verb}？")
    assert not result.can_generate_sql and result.selected_refs == [SALES]


@pytest.mark.parametrize(
    ("question", "expected_sql", "expected_refs"),
    [
        ("按航线类型拆解机票净销售额", True, {MAIN, SALES}),
        ("按照航线类型分析机票净销售额", True, {MAIN, SALES}),
        ("查询机票净销售额，按航线类型进行分组", True, {MAIN, SALES}),
        ("按原口径查询机票净销售额，并分析趋势", True, {SALES}),
        ("按航线类型查看机票净销售额，再分析趋势", True, {SALES}),
        ("按航线类型，分析机票净销售额", True, {MAIN, SALES}),
        ("按旅客星座分析机票净销售额", False, None),
        ("按旅客星座，统计机票净销售额", False, None),
        ("按支付方式统计机票净销售额", False, None),
        ("按标准舱位统计机票净销售额", False, None),
        ("按查询渠道统计机票净销售额", False, None),
        ("按计算方式汇总机票净销售额", False, None),
        ("按规则类型统计机票净销售额", False, None),
        ("按统计周期汇总机票净销售额", False, None),
        ("按分析渠道统计机票净销售额", False, None),
        ("按航线类型、支付方式分析机票净销售额", False, None),
        ("按航线类型、统计周期汇总机票净销售额", False, None),
        ("按航线类型和分析渠道统计机票净销售额", False, None),
        ("按航线类型及分析渠道汇总机票净销售额", False, None),
        ("按航线类型，分析渠道汇总机票净销售额", False, None),
        ("按航线类型、 分析渠道汇总机票净销售额", False, None),
        ("按航线类型拆解机票净销售额，再按旅客星座统计机票净销售额", False, None),
    ],
)
def test_grouping_phrases_and_cross_clause_guards(snapshot, question, expected_sql, expected_refs):
    result, _ = decide(snapshot, question)
    assert result.can_generate_sql is expected_sql
    if expected_refs is None:
        assert result.reason == "缺少可验证的分组维度。"
    else:
        assert set(result.selected_refs) == expected_refs


def test_session_page_keeps_snapshot_across_delete(chat):
    client, _ = chat
    engine = client.app.state.engine
    with engine.connect() as conn:
        assert conn.exec_driver_sql("PRAGMA journal_mode=WAL").scalar() == "wal"
    saved = data(client.post(API, json=KB))
    deleted = False

    def remove_between_reads(conn, cursor, sql, params, context, many):
        nonlocal deleted
        if not deleted and "count(" in sql and "FROM chat_sessions" in sql:
            with engine.begin() as writer:
                writer.execute(delete(ChatSession).filter_by(session_id=saved["session_id"]))
            deleted = True

    event.listen(engine, "after_cursor_execute", remove_between_reads)
    try:
        page = data(client.get(API, params={"project_id": KB["project_id"]}))
    finally:
        event.remove(engine, "after_cursor_execute", remove_between_reads)
    assert deleted and page["total"] == 1 and page["items"] == [saved]
    assert data(client.get(API, params={"project_id": KB["project_id"]}))["total"] == 0


def test_proposal_retry_reuses_receipt(warehouse):
    client = warehouse[0]
    root = "/api/v1/distillation/proj_dw"
    body = dict(title="手工提案", files=[native_files()[0]])

    def submit(key):
        headers = {"Idempotency-Key": key} if key else {}
        return data(client.post(root + "/proposals", json=body, headers=headers))["proposal_id"]

    first = submit("draft-1")
    assert submit("draft-1") == first
    changed = client.post(
        root + "/proposals",
        json=dict(body, title="另一份提案"),
        headers={"Idempotency-Key": "draft-1"},
    )
    assert changed.status_code == 409 and changed.json()["code"] == "IDEMPOTENCY_KEY_REUSED"
    assert data(client.get(root + "/items"))["total"] == 1
    assert len({first, submit("draft-2"), submit(None), submit(None)}) == 4


def test_proposal_retry_with_unset_random_ids_reuses_receipt(warehouse):
    client = warehouse[0]
    root = "/api/v1/distillation/proj_dw"
    body = {
        "source": "manual",
        "title": "含证据的手工提案",
        "files": [native_files()[0]],
        "evidence_items": [
            {
                "source_type": "manual",
                "target_ref": "metric:air__net_sales",
                "excerpt": "机票净销售额按航线类型核算",
                "scope": "air",
            }
        ],
        "pending_items": [{"target_ref": "metric:air__net_sales", "description": "待人工核对口径"}],
    }
    headers = {"Idempotency-Key": "random-defaults-1"}
    first = data(client.post(root + "/proposals", json=body, headers=headers))["proposal_id"]
    # Retrying identical JSON (without explicit evidence_id/item_id) must replay cleanly.
    second = data(client.post(root + "/proposals", json=body, headers=headers))["proposal_id"]
    assert second == first
    # First-time concurrent same-key race (fresh key, barrier-synchronized) creates exactly 1 row.
    race_headers = {"Idempotency-Key": "concurrent-first-1"}
    barrier = threading.Barrier(2)

    def submit_race():
        barrier.wait(timeout=5)
        return data(client.post(root + "/proposals", json=body, headers=race_headers))[
            "proposal_id"
        ]

    with ThreadPoolExecutor(max_workers=2) as pool:
        r1 = pool.submit(submit_race)
        r2 = pool.submit(submit_race)
        pid_a, pid_b = r1.result(), r2.result()
    assert pid_a == pid_b and pid_a != first
    assert data(client.get(root + "/items"))["total"] == 2
    # Modifying actual payload content under the same key must still return 409.
    mutated = {**body, "evidence_items": [{**body["evidence_items"][0], "excerpt": "已修改证据"}]}
    conflict = client.post(root + "/proposals", json=mutated, headers=headers)
    assert conflict.status_code == 409 and conflict.json()["code"] == "IDEMPOTENCY_KEY_REUSED"


def test_proposal_replay_enforces_revoked_and_restricted_review_permissions(warehouse):
    client = warehouse[0]
    engine = client.app.state.engine
    settings = client.app.state.settings
    root = "/api/v1/distillation/proj_dw"
    writer_headers = seed_user_headers(
        settings,
        user_id="writer_u1",
        username="writer_u1",
        role_id="maintainer",
    )
    now = datetime.now(UTC)
    with create_session_factory(engine).begin() as db:
        db.add(
            IamRole(
                role_id="author_only",
                name="Author Only",
                description="Manual proposal creation without review detail access",
                permissions_json='["knowledge:assets"]',
                is_builtin=False,
                enabled=True,
                version=1,
                created_at=now,
                updated_at=now,
            )
        )
        db.add(
            ProjectMember(
                project_id="proj_dw",
                user_id="writer_u1",
                role_id="maintainer",
                created_at=now,
                updated_at=now,
            )
        )
    body = dict(title="权限重放验证", files=[native_files()[0]])
    key_headers = {**writer_headers, "Idempotency-Key": "perm-replay-1"}
    created = data(client.post(root + "/proposals", json=body, headers=key_headers))
    pid = created["proposal_id"]

    # Admin edits title/summary on rev 2 and rejects with a confidential review rationale.
    edited = client.patch(
        f"{root}/items/{pid}/draft",
        json={
            "expected_revision": 1,
            "title": "审校机密标题",
            "summary": "审校机密摘要",
            "decision_rationale": "内部审校修订说明",
        },
    )
    assert edited.status_code == 200, edited.text
    decided = client.post(
        f"{root}/items/{pid}/decide",
        json={
            "action": "reject",
            "expected_revision": 2,
            "comment": "内部审校机密意见",
        },
    )
    assert decided.status_code == 200, decided.text

    # Downgrade writer_u1 to a creation-only role (knowledge:assets without distill:manage).
    with create_session_factory(engine).begin() as db:
        db.get(IamUser, "writer_u1").role_id = "author_only"
        member = db.scalar(
            select(ProjectMember).filter_by(project_id="proj_dw", user_id="writer_u1")
        )
        member.role_id = "author_only"
    # Confirm normal detail endpoint is denied.
    assert client.get(f"{root}/items/{pid}", headers=writer_headers).status_code == 403
    # Idempotent replay returns creation-only receipt and discloses ZERO review edits/decisions.
    replayed = data(client.post(root + "/proposals", json=body, headers=key_headers))
    assert replayed["proposal_id"] == pid
    assert replayed["title"] == "权限重放验证"
    assert replayed["summary"] == ""
    assert replayed["status"] == "pending_review"
    assert replayed["current_revision"] == 1
    assert len(replayed["revisions"]) == 1 and replayed["revisions"][0]["revision"] == 1
    assert replayed["decisions"] == []
    assert replayed["rejected_reason"] is None
    assert replayed["rejected_by_username"] is None
    for secret in ("内部审校机密意见", "审校机密标题", "审校机密摘要", "内部审校修订说明"):
        assert secret not in str(replayed)

    # A receipt that recorded distill:manage requirement (e.g. re-attestation) must reject replay
    # with 403 once distill:manage is revoked.
    with create_session_factory(engine).begin() as db:
        rec = db.scalar(select(AuthAuditLog).filter_by(action="distillation_proposal_receipt"))
        rec.legacy_key = "distill:manage,knowledge:assets"
    assert client.post(root + "/proposals", json=body, headers=key_headers).status_code == 403

    # A receipt with missing/NULL, empty-segment, unknown, or malformed legacy_key must fail
    # closed with 403 IAM_PERMISSION_DENIED (never 200 or 422).
    for bad_legacy_key in (
        None,
        "",
        "   ",
        ",knowledge:assets",
        "knowledge:assets,  ",
        "unknown:role",
    ):
        with create_session_factory(engine).begin() as db:
            rec = db.scalar(select(AuthAuditLog).filter_by(action="distillation_proposal_receipt"))
            rec.legacy_key = bad_legacy_key
        denied = client.post(root + "/proposals", json=body, headers=key_headers)
        assert denied.status_code == 403 and denied.json()["code"] == "IAM_PERMISSION_DENIED"

    # Restore single permission then completely remove project membership -> must return 403.
    with create_session_factory(engine).begin() as db:
        rec = db.scalar(select(AuthAuditLog).filter_by(action="distillation_proposal_receipt"))
        rec.legacy_key = "knowledge:assets"
        db.execute(delete(ProjectMember).filter_by(project_id="proj_dw", user_id="writer_u1"))
    revoked = client.post(root + "/proposals", json=body, headers=key_headers)
    assert revoked.status_code == 403


def test_proposal_receipt_write_failure_rolls_back_and_key_remains_reusable(warehouse):
    client = warehouse[0]
    engine = client.app.state.engine
    root = "/api/v1/distillation/proj_dw"
    body = dict(title="事务回滚验证", files=[native_files()[0]])
    headers = {"Idempotency-Key": "rollback-key-1"}
    failed_once = False

    def fail_receipt_insert(conn, cursor, statement, parameters, context, executemany):
        nonlocal failed_once
        if (
            not failed_once
            and "INSERT INTO auth_audit_logs" in statement
            and "distillation_proposal_receipt" in str(parameters)
        ):
            failed_once = True
            raise RuntimeError("simulated receipt write failure")

    event.listen(engine, "before_cursor_execute", fail_receipt_insert)
    try:
        with pytest.raises(RuntimeError, match="simulated receipt write failure"):
            client.post(root + "/proposals", json=body, headers=headers)
    finally:
        event.remove(engine, "before_cursor_execute", fail_receipt_insert)
    assert failed_once
    with create_session_factory(engine)() as db:
        assert db.scalars(select(DistillationProposal)).all() == []
        assert (
            db.scalars(select(AuthAuditLog).filter_by(action="distillation_proposal_receipt")).all()
            == []
        )
    # Key was never consumed; retrying succeeds cleanly.
    created = data(client.post(root + "/proposals", json=body, headers=headers))
    assert created["proposal_id"]
    assert (
        data(client.post(root + "/proposals", json=body, headers=headers))["proposal_id"]
        == (created["proposal_id"])
    )


def test_proposal_key_is_scoped_to_project_and_submitter(warehouse):
    client = warehouse[0]
    peer = seed_user_headers(
        client.app.state.settings, user_id="peer", username="peer", role_id="admin"
    )
    data(
        client.post("/api/v1/projects", json=dict(id="another", name="另一项目", type="warehouse"))
    )
    body = dict(title="手工提案", files=[native_files()[0]])

    def submit(project, actor_headers):
        response = client.post(
            f"/api/v1/distillation/{project}/proposals",
            json=body,
            headers={**actor_headers, "Idempotency-Key": "shared-key"},
        )
        return data(response)["proposal_id"]

    assert len({submit("proj_dw", {}), submit("proj_dw", peer), submit("another", {})}) == 3
