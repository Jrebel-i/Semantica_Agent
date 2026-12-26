"""S01/S12/S13. Use the isolated PostgreSQL fixture from backend/ with
PYTHONPATH=src:tests python -m pytest -s -q ../scripts/bench_admin.py.
The 10k registries are stress scenarios. Refresh planner statistics before
each measurement series so automatic analysis cannot change plans midway.
"""

from bench_common import measure
from bench_operations import NOW
from semantica_agent.config import RunnerImage
from semantica_agent.modules.builds.models import CurrentRelease
from semantica_agent.modules.evaluation.cases import CaseRevision, select_enabled
from semantica_agent.modules.evaluation.recall import EvaluationExclusions
from semantica_agent.modules.evaluation.runs import KIND, Batch
from semantica_agent.modules.evaluation.scoring import compare
from semantica_agent.modules.iam.models import AuthAuditLog
from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.operations.models import AgentRunner, ModelCapabilitySnapshot
from semantica_agent.modules.operations.runners import list_ready_runners_and_capabilities
from semantica_agent.modules.system.models import SystemEvent
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_agent_runners_and_probes import DIGEST_PI_V1, runner_catalog
from test_eval_scoring import reviewed_result
from test_pg_retrieval import _view
from test_pg_store import sandbox_pg as sandbox_pg
from test_pg_store import stores as stores


def test_evaluation():
    for size in (1, 100):
        variants = frozenset(f"订单 {i} 的销售额" for i in range(size))

        def exclude(variants=variants):
            rules = EvaluationExclusions(frozenset(), variants)
            hits = [rules.excludes(str(i), f"订单{i}的销售额？") for i in range(100)]
            assert sum(hits) == len(variants)
            return hits

        measure(f"ticket_exclusions_100x{size}", exclude)

    cols = ["x", "y"]
    gold = reviewed_result(cols, tolerance=1)
    left = [dict(x=i, y=v) for i in range(0, 256, 4) for v in (0, 2)]
    right = [dict(x=r["x"] + (1 if not r["y"] else 0), y=r["y"]) for r in left]

    def check():
        matched = compare(gold, cols, left, cols, right)
        assert matched
        return matched

    measure("eval_two_column_matching_128", check)


def test_management(sandbox_pg, stores):
    client, owner, *_ = sandbox_pg
    pid = stores[0]
    state = client.app.state
    assert state.engine.dialect.name == "postgresql"
    url = "/api/v1/admin/agent-runners"
    version = client.get(url).json()["data"]["items"][0]["version"]

    def update():
        nonlocal version
        response = client.patch(url + "/pi", json=dict(expected_version=version, enabled=True))
        assert response.status_code == 200
        version += 1
        row = response.json()["data"]
        assert row["agent_id"] == "pi" and row["version"] == version and not row["selectable"]
        return {k: v for k, v in row.items() if k not in ("version", "updated_at_utc")}

    def choices():
        result = list_ready_runners_and_capabilities(state.engine, state.settings)
        assert result == ([], [])
        return result

    def registry():
        reply = client.get(url)
        assert reply.status_code == 200
        result = reply.json()["data"]
        assert result["selectable_count"] == 0 and len(result["items"]) == total + 3
        for item in result["items"]:
            del item["updated_at_utc"]
        return result

    def selected():
        with Session(state.engine) as db:
            (row,) = select_enabled(db, pid, ["case9"])
            assert row.case_id == "case9" and row.revision == 2
            return row.case_id, row.revision

    def export():
        reply = client.get("/api/v1/admin/audit-logs/export", params=dict(project_id="bench"))
        if total > 10000:
            assert reply.status_code == 422 and reply.json()["code"] == "AUDIT_EXPORT_LIMIT"
            return reply.json()["code"]
        assert reply.status_code == 200 and reply.content.count(b"\n") == total + 1
        return reply.content

    def events():
        result = client.get("/api/v1/system/events?project_id=bench&search=missing")
        page = result.json()["data"]
        assert result.status_code == 200 and not page["total"]
        return page

    previous = 0
    for total in (100, 10_001):
        with Session(owner) as db, db.begin():
            for i in range(previous, total):
                db.add(
                    AgentRunner(
                        agent_id=f"r{i}",
                        display_name="Agent",
                        npm_package="agent",
                        pinned_version="1.0.0",
                        protocol_family="pi_rpc",
                        created_at=NOW,
                        updated_at=NOW,
                    )
                )
                db.add(
                    AuthAuditLog(
                        audit_id=f"a{i}",
                        action="login",
                        outcome="success",
                        request_id="req_bench",
                        category="iam",
                        project_id="bench",
                        created_at=NOW,
                    )
                )
                db.add(
                    SystemEvent(
                        id=f"e{i}",
                        project_id="bench",
                        category="note",
                        severity="info",
                        title="系统测试记录",
                        detail="筛选查询",
                        request_id="req_bench",
                        created_at=NOW,
                    )
                )
                for rev in (1, 2):
                    db.add(
                        CaseRevision(
                            case_id=f"case{i}",
                            project_id=pid,
                            actor_id="admin",
                            revision=rev,
                            gold={"question": "订单", "expected_answer": "已出票"},
                            status="approved" if rev == 2 else "pending_review",
                            created_at=NOW,
                            updated_at=NOW,
                        )
                    )
                if i % 500 == 0:
                    db.flush()
        previous = total
        with owner.begin() as conn:
            conn.exec_driver_sql(
                "ANALYZE agent_runners, auth_audit_logs, system_events, eval_case_revisions"
            )
        if total == 100:
            measure("runner_registry_http_100", registry)
        for name, action in (
            ("runner_patch_http", update),
            ("runner_choices", choices),
            ("eval_select_one", selected),
            ("audit_export_http", export),
            ("event_empty_http", events),
        ):
            measure(f"{name}_{total}", action)

    view = _view(stores, "国内")
    with Session(owner) as db, db.begin():
        db.add(CurrentRelease(project_id=pid, release_id=view.release_id))

    def oversized_batch():
        payload = dict(agent_runner="pi", model_id="qwen3-coder-plus", client_request_id="bench")
        reply = client.post(f"/api/v1/eval/{pid}/runs", json=payload)
        assert reply.status_code == 422 and reply.json()["code"] == "INVALID_CASE", reply.text
        return reply.json()["code"]

    measure("eval_oversized_batch_http_10001", oversized_batch)
    with Session(owner) as db:
        assert not db.scalar(select(Batch.run_id).filter_by(project_id=pid))
        assert not db.scalar(select(BackgroundJob.job_id).filter_by(project_id=pid, kind=KIND))

    # Also check a real selection with capability snapshots and an approved image.
    configured = state.settings.model_copy(update={"chat_sandbox": runner_catalog()})
    with Session(owner) as db, db.begin():
        pi = db.get(AgentRunner, "pi")
        pi.active_version, pi.active_image_digest = pi.pinned_version, DIGEST_PI_V1
        pi.handshake_verified, pi.readiness_status = True, "ready"
        pi.protocol_capabilities_json = '{"streaming":true,"mcp_http":true,"tool_cancel":true}'
        for i in range(25):
            db.add(
                ModelCapabilitySnapshot(
                    snapshot_id=f"snapshot{i}",
                    model_id=f"model{i}",
                    gateway_base_url=configured.default_litellm_base_url,
                    gateway_config_version=1,
                    vision_status="supported",
                    thinking_status="unsupported",
                    probe_status="ok",
                    probed_at=NOW,
                    created_at=NOW,
                    updated_at=NOW,
                )
            )

    def populated_choices():
        ready, caps = list_ready_runners_and_capabilities(state.engine, configured, now=NOW)
        assert [row.agent_id for row in ready] == ["pi"]
        assert len(caps) == 25 and not any(c.snapshot_stale for c in caps)
        return ready, caps

    def selection(pair):
        ready, caps = pair
        return (
            [r.model_dump(exclude={"updated_at_utc"}) for r in ready],
            [c.model_dump() for c in caps],
        )

    measure("runner_choices_ready_10001", populated_choices, result=selection)

    # Stress the many-approved-builds case separately from a mostly disabled registry.
    images = {
        f"r{i}": RunnerImage(
            agent_id=f"r{i}",
            npm_package="agent",
            pinned_version="1.0.0",
            protocol_family="pi_rpc",
            image=f"test/agent@sha256:{i:064x}",
        )
        for i in range(1000)
    }
    configured.chat_sandbox.runner_images = tuple(images.values())
    with Session(owner) as db, db.begin():
        for row in db.scalars(select(AgentRunner).where(AgentRunner.agent_id.in_(images))):
            row.active_version = row.pinned_version
            row.active_image_digest = images[row.agent_id].build()["image_digest"]
            row.handshake_verified, row.readiness_status = True, "ready"
            row.protocol_capabilities_json = '{"streaming":true,"mcp_http":true,"tool_cancel":true}'
    expected = ["pi", *sorted(images)]

    def many_choices():
        ready, caps = list_ready_runners_and_capabilities(state.engine, configured, now=NOW)
        assert [row.agent_id for row in ready] == expected
        assert len(caps) == 25 and all(row.selectable for row in ready)
        return ready, caps

    measure("runner_choices_1001_ready_of_10001", many_choices, result=selection)
