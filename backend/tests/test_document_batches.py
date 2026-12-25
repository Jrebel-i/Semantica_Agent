"""S04.4 public upload, execution, import and reader contracts."""

import pytest
from test_document_migration import _FakeDualModelClient
from test_document_snapshots import ZONE, confirm, stage
from test_document_snapshots import kb as kb


def test_missing_verifier_window_stops_before_generation(kb):
    client, settings = kb
    settings.platform_model_budgets.pop("qwen-max")
    result = stage(client)
    assert result["status"] == "failed"
    assert result["error_code"] == "MODEL_WINDOW_UNKNOWN"
    assert not client.app.state.zone_a_migration_client.generate_calls


@pytest.mark.parametrize("compact", [False, True])
def test_short_document_sends_numbered_text_once_with_independent_reserves(
    kb, monkeypatch, compact
):
    import io
    import json

    from semantica_agent.modules.documents.migrator import HttpPlatformDualModelClient

    client, settings = kb
    gateway = client.app.state.zone_a_migration_client
    if compact:
        settings.zone_a_disable_thinking_models = {"qwen-plus"}
    requests = []

    def complete(request, **_):
        requests.append(request.data)
        body = json.loads(request.data)
        data = json.loads(body["messages"][1]["content"])
        reply = (
            gateway.generate_structured_candidates(**data)
            if len(requests) == 1
            else gateway.verify_structured_candidates(**data)
        )
        return io.BytesIO(
            json.dumps(
                dict(choices=[dict(message=dict(content=json.dumps(reply)), finish_reason="stop")])
            ).encode()
        )

    monkeypatch.setattr("urllib.request.urlopen", complete)
    client.app.state.zone_a_migration_client = HttpPlatformDualModelClient()
    assert stage(client)["stage"] == "staged_candidate"
    assert len(requests) == 2
    for request in requests:
        body = json.loads(request)
        assert request.decode().count("有效订单需已出票且非测试单。") == 1
        instruction = body["messages"][0]["content"]
        assert "disable_thinking" not in request.decode()
        if compact and body["model"] == "qwen-plus":
            assert body["thinking"] == {"type": "disabled"}
        else:
            assert "thinking" not in body
        assert "direct fields" in instruction and "nested evidence" in instruction
        assert "compact JSON" in instruction and "missing external" in instruction
        assert "normalized_term" in instruction and "summary_claim" in instruction
        assert "start_line" in instruction and "end_line" in instruction
        assert body["max_tokens"] == settings.platform_model_budgets[body["model"]].output
        settings.platform_model_budgets[body["model"]].check(request)
    assert len(requests[1]) > len(requests[0])


def test_exact_window_includes_output_and_safety_margin():
    from semantica_agent.request_budget import BudgetError, ModelBudget

    limits = ModelBudget(window=13, output=6, margin=4)
    assert limits.check("字".encode()) == 3
    with pytest.raises(BudgetError):
        limits.check("字!".encode())


class Batches(_FakeDualModelClient):
    def verify_structured_candidates(self, **kwargs):
        result = super().verify_structured_candidates(**kwargs)
        rows = kwargs["lines"]
        result["boundary_status"] = "ok"
        result["covered_ranges"] = [
            dict(
                start_line=rows[0]["line_no"],
                end_line=rows[-1]["line_no"],
                start_offset=rows[0].get("start_offset"),
                end_offset=rows[-1].get("end_offset"),
            )
        ]
        return result

    def generate_structured_candidates(self, **kwargs):
        self.generate_calls.append(kwargs)
        line = kwargs["lines"][-1]
        anchor = dict(
            section_id=line["section_id"], start_line=line["line_no"], end_line=line["line_no"]
        )
        return dict(
            candidates=[dict(term="订单", summary="已出票", **anchor)],
            mentions=[
                dict(
                    normalized_term="订单",
                    summary_claim="已出票",
                    triage_category="DEFINITIONAL",
                    **anchor,
                )
            ],
            pending_verification_items=[],
        )


def test_large_table_resumes_only_failed_verification_and_locates_each_source(kb):
    from fastapi.testclient import TestClient

    from semantica_agent.app import create_app
    from semantica_agent.request_budget import ModelBudget

    client, settings = kb
    settings.platform_model_budgets["qwen-max"] = ModelBudget(window=8000, output=1024, margin=512)
    gateway = client.app.state.zone_a_migration_client = Batches()
    gateway.fail_verify = True
    text = (
        "\n\n## 对照\n|状态码|含义|\n|---|---|\n"
        + "|ISSUED|已出票|\n" * 30
        + "|LONG|"
        + "订单" * 1600
        + "|"
    )
    task = stage(client, text)
    assert task["status"] == "failed"
    assert len(task.get("batches", [])) > 4, task.get("error_code")
    assert task["batches"][0]["stage"] == "verify_failed"
    url = f"{ZONE}/migration-tasks/{task['task_id']}"
    assert client.post(url + "/confirm", json=dict(manifest_sha256="a" * 64)).status_code == 409
    with TestClient(create_app(settings), headers=dict(client.headers)) as resumed:
        gateway.fail_verify = False
        resumed.app.state.zone_a_migration_client = gateway
        assert resumed.post(url + "/retry").status_code == 200
        done = resumed.post(url + "/run").json()["data"]
        assert done["stage"] == "staged_candidate", done
        assert len(gateway.generate_calls) == len(done["batches"]) == len(gateway.verify_calls) - 1
        assert all(row["stage"] == "verified" for row in done["batches"])
        confirm(resumed, settings, done)
        detail = resumed.get(f"{ZONE}/documents/{task['doc_id']}").json()["data"]
    calls = gateway.generate_calls
    assert any(
        c["kind"] == "table_header" and c["line_no"] == 5 for call in calls for c in call["context"]
    )
    assert any(c["kind"] == "breadcrumb" for call in calls for c in call["context"])
    assert all("normalized_text" not in call for call in calls)
    assert all(len(call["generated_payload"]["mentions"]) == 1 for call in gateway.verify_calls)
    large = [ln for call in calls for ln in call["lines"] if ln["line_no"] == 37]
    assert len(large) > 1
    assert "".join(line["text"] for line in large) == detail["lines"][36]["text"]
    assert large[0]["start_offset"] == 0 and large[-1]["end_offset"] == len(
        detail["lines"][36]["text"]
    )
    assert all(x["end_offset"] == y["start_offset"] for x, y in zip(large, large[1:], strict=False))


def test_uncertain_call_requires_reconciliation_and_prior_attempt_cannot_overwrite(kb):
    client, settings = kb

    class Timeout(Batches):
        def verify_structured_candidates(self, **kwargs):
            raise TimeoutError("private response data")

    client.app.state.zone_a_migration_client = Timeout()
    task = stage(client)
    assert task["error_code"] == "MODEL_RESULT_UNKNOWN"
    assert "private" not in task["error_detail"]
    call_id = task.get("outstanding_call_id")
    assert call_id and len(call_id) == 32
    url = f"{ZONE}/migration-tasks/{task['task_id']}"
    assert client.post(url + "/retry").status_code == 409
    assert client.post(url + "/run").json()["data"] == task
    assert client.post(url + "/retry?reconciled_call_id=" + "a" * 32).status_code == 409
    assert client.post(url + "/retry?reconciled_call_id=" + call_id).status_code == 200
    gateway = client.app.state.zone_a_migration_client = Batches()
    assert client.post(url + "/run").json()["data"]["stage"] == "staged_candidate"
    assert len(gateway.generate_calls) == 0 and len(gateway.verify_calls) == 1


@pytest.mark.parametrize(
    ("case", "code"),
    [
        ("但上述订单不包括赠票。", "CROSS_BATCH_EXCEPTION"),
        ("遗漏", "MENTION_COVERAGE_MISMATCH"),
        ("空洞", "SOURCE_COVERAGE_MISMATCH"),
        ("重复", "DUPLICATE_EVIDENCE"),
        ("越界", "BATCH_ANCHOR_INVALID"),
        ("警告", "BATCH_WARNING"),
    ],
)
def test_document_gate_never_publishes_partial_results(kb, case, code):
    from semantica_agent.request_budget import ModelBudget

    client, settings = kb
    baseline = confirm(client, settings, stage(client))
    settings.platform_model_budgets["qwen-max"] = ModelBudget(window=7000, output=1024, margin=512)

    class BadBatch(Batches):
        def verify_structured_candidates(self, **kwargs):
            result = super().verify_structured_candidates(**kwargs)
            if len(self.verify_calls) == 2:
                mentions = result["verified_mentions"]
                if case == "空洞":
                    result.pop("covered_ranges")
                if case == "遗漏":
                    result["verified_mentions"] = []
                elif case == "重复":
                    result["verified_mentions"] = mentions * 2
                elif case == "越界":
                    result["verified_mentions"] = [dict(mentions[0], start_line=1, end_line=1)]
                elif case == "警告":
                    result["status"] = "warning"
            return result

    client.app.state.zone_a_migration_client = BadBatch()
    task = stage(client, "\n\n## 对照\n" + "|ISSUED|已出票|\n" * 30 + case)
    assert task["status"] == "verify_warning"
    assert not task["candidate_manifest_sha256"]
    detail = client.get(f"{ZONE}/documents/{task['doc_id']}").json()["data"]
    assert detail["published_version_id"] == baseline["version_id"]
    assert code in [d["code"] for d in detail["verification_diffs"]]
    assert any(batch["stage"] == "verify_warning" for batch in task["batches"])


def test_frozen_window_change_rejected_and_unprivileged_retry_forbidden(kb):
    from test_zone_c_git_commit import _seed_user_headers

    from semantica_agent.request_budget import ModelBudget

    client, settings = kb
    gateway = client.app.state.zone_a_migration_client
    gateway.fail_verify = True
    task = stage(client)
    url = f"{ZONE}/migration-tasks/{task['task_id']}"
    viewer = _seed_user_headers(settings, user_id="usr_other", username="viewer", role_id="user")
    assert (
        client.post(url + "/retry?reconciled_call_id=" + "a" * 32, headers=viewer).status_code
        == 403
    )
    assert client.get(ZONE + "/migration-tasks", headers=viewer).status_code == 403
    original = settings.platform_model_budgets["qwen-plus"]
    settings.platform_model_budgets["qwen-plus"] = ModelBudget(
        window=65536, output=4096, margin=512
    )
    assert client.post(url + "/retry").status_code == 200
    assert client.post(url + "/run").json()["data"]["error_code"] == "BATCH_PLAN_CHANGED"
    assert len(gateway.generate_calls) == len(gateway.verify_calls) == 1
    settings.platform_model_budgets["qwen-plus"] = original
    gateway.fail_verify = False
    assert client.post(url + "/retry").status_code == 200
    assert client.post(url + "/run").json()["data"]["stage"] == "staged_candidate"
    assert len(gateway.generate_calls) == 1 and len(gateway.verify_calls) == 2


@pytest.mark.parametrize("kind", ["pdf", "docx"])
def test_page_and_paragraph_offsets_survive_historical_import(kb, kind):
    from test_documents import _build_docx_bytes, _build_pdf_bytes

    from semantica_agent.request_budget import ModelBudget

    client, settings = kb
    settings.platform_model_budgets["qwen-max"] = ModelBudget(window=7000, output=1024, margin=512)
    client.app.state.zone_a_migration_client = Batches()
    text = "净结算金额以清分账单为准。" * 100
    if kind == "pdf":
        raw = _build_pdf_bytes([["1. 总则"], [text]])
        field = "page_number"
    else:
        raw = _build_docx_bytes([("Heading1", "Word 结算规章"), (None, text)])
        field = "paragraph_index"
    upload = client.post(ZONE + "/documents", files=[("files", ("rules." + kind, raw))]).json()[
        "data"
    ]["items"][0]
    task = client.post(f"{ZONE}/migration-tasks/{upload['task_id']}/run").json()["data"]
    confirm(client, settings, task)
    data = client.get(
        f"{ZONE}/documents/{task['doc_id']}", params={"version_id": task["version_id"]}
    ).json()["data"]
    assert data["lines"][1][field] == 2
    pieces = [item for item in data["latest_task"]["batches"] if item["start_line"] == 2]
    assert len(pieces) > 1 and all(item[field] == 2 for item in pieces)
    assert any(item["end_offset"] == len(text) for item in data["mentions"])


def test_oversize_generation_never_sent_to_verifier(kb):
    from semantica_agent.request_budget import ModelBudget

    client, settings = kb
    settings.platform_model_budgets["qwen-max"] = ModelBudget(window=7000, output=1024, margin=512)

    class Large(Batches):
        def generate_structured_candidates(self, **kwargs):
            generated = super().generate_structured_candidates(**kwargs)
            generated["candidates"][0]["summary"] = "订单" * 1000
            return generated

    gateway = client.app.state.zone_a_migration_client = Large()
    task = stage(client)
    assert task["error_code"] == "MODEL_WINDOW_EXCEEDED" and task["failure_stage"] == "verify"
    assert gateway.generate_calls and not gateway.verify_calls


def test_truncated_generation_does_not_become_a_reusable_success(kb):
    client, _ = kb

    class Truncated(Batches):
        def generate_structured_candidates(self, **kwargs):
            return dict(super().generate_structured_candidates(**kwargs), truncated=True)

    gateway = client.app.state.zone_a_migration_client = Truncated()
    item = stage(client)
    assert item["status"] == "failed" and item["failure_stage"] == "generate"
    assert not gateway.verify_calls
    tasks = client.get(
        ZONE + "/migration-tasks", params={"doc_id": item["doc_id"], "page_size": 1}
    ).json()["data"]
    assert tasks["items"][0]["batches"][0]["stage"] == "generate_failed"
    assert tasks["total"] == 1
    url = f"{ZONE}/migration-tasks/{item['task_id']}"
    assert client.post(url + "/retry").status_code == 200
    fresh = client.app.state.zone_a_migration_client = Batches()
    assert client.post(url + "/run").json()["data"]["stage"] == "staged_candidate"
    assert len(fresh.generate_calls) == 1


def test_gateway_timeout_requires_manual_reconciliation(kb, monkeypatch):
    import urllib.error

    from semantica_agent.modules.documents.migrator import HttpPlatformDualModelClient

    client, settings = kb
    _migration_limits(settings)
    requests = []

    def timeout(request, **_):
        requests.append(request)
        raise urllib.error.HTTPError(request.full_url, 504, "Gateway Timeout", {}, None)

    monkeypatch.setattr("urllib.request.urlopen", timeout)
    client.app.state.zone_a_migration_client = HttpPlatformDualModelClient()
    task = stage(client)
    assert len(requests) == 1
    assert task["error_code"] == "MODEL_RESULT_UNKNOWN"
    assert task["outstanding_call_id"]
    assert client.post(f"{ZONE}/migration-tasks/{task['task_id']}/retry").status_code == 409


def test_live_gateway_call_cannot_be_taken_over(kb):
    client, _ = kb
    attempts = []

    class Live(Batches):
        def generate_structured_candidates(self, **kwargs):
            tasks = client.get(ZONE + "/migration-tasks").json()["data"]["items"]
            task = tasks[0]
            url = f"{ZONE}/migration-tasks/{task['task_id']}/retry"
            result = client.post(url, params={"reconciled_call_id": kwargs["call_id"]})
            attempts.append((result.status_code, task["outstanding_call_id"]))
            return super().generate_structured_candidates(**kwargs)

    client.app.state.zone_a_migration_client = Live()
    task = stage(client)
    assert attempts == [(409, None)]
    assert task["stage"] == "staged_candidate"


@pytest.mark.parametrize("side", ["generate", "verify"])
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("summary_claim", None),
        ("summary_claim", "  "),
        ("summary_claim", 123),
        ("triage_category", None),
        ("triage_category", "unsupported"),
    ],
)
def test_incomplete_mention_cannot_become_a_definition(kb, side, field, value):
    client, _ = kb

    class Invalid(_FakeDualModelClient):
        def corrupt(self, item):
            if value is None:
                item.pop(field)
            else:
                item[field] = value

        def generate_structured_candidates(self, **kwargs):
            result = super().generate_structured_candidates(**kwargs)
            if side == "generate":
                self.corrupt(result["mentions"][0])
            return result

        def verify_structured_candidates(self, **kwargs):
            result = super().verify_structured_candidates(**kwargs)
            if side == "verify":
                item = dict(result["verified_mentions"][0])
                self.corrupt(item)
                result["verified_mentions"] = [item]
            return result

    client.app.state.zone_a_migration_client = Invalid()
    task = stage(client)
    assert task["status"] in {"failed", "verify_warning"}
    assert not task["candidate_manifest_sha256"]
    assert not client.get(f"{ZONE}/documents/{task['doc_id']}").json()["data"]["mentions"]


@pytest.mark.parametrize(
    ("case", "code"),
    [
        ("left_negation", "CROSS_BATCH_EXCEPTION"),
        ("missing_review", "BOUNDARY_UNCONFIRMED"),
        ("lost_claim", "MENTION_COVERAGE_MISMATCH"),
        ("empty_result", "BOUNDARY_UNCONFIRMED"),
        ("changed_claim", "MENTION_COVERAGE_MISMATCH"),
        ("copied_context", "DUPLICATE_EVIDENCE"),
    ],
)
def test_boundary_compares_both_sources_and_claims(kb, case, code):
    from semantica_agent.request_budget import ModelBudget

    client, settings = kb
    settings.platform_model_budgets["qwen-max"] = ModelBudget(window=7000, output=1024, margin=512)

    class Boundary(Batches):
        def generate_structured_candidates(self, **kwargs):
            result = super().generate_structured_candidates(**kwargs)
            if kwargs["lines"][0].get("start_offset") and case == "empty_result":
                result["mentions"] = []
                result["candidates"] = []
            if kwargs["lines"][0].get("start_offset") and case == "lost_claim":
                result["mentions"] = []
            if kwargs["lines"][0].get("start_offset") and case == "copied_context":
                for item in result["mentions"] + result["candidates"]:
                    item.update(start_offset=0, end_offset=1)
            return result

        def verify_structured_candidates(self, **kwargs):
            result = super().verify_structured_candidates(**kwargs)
            if kwargs["lines"][0].get("start_offset"):
                if case == "missing_review":
                    result.pop("boundary_status", None)
                if case == "changed_claim":
                    result["verified_mentions"] = [
                        dict(result["verified_mentions"][0], summary_claim="未出票")
                    ]
            return result

    client.app.state.zone_a_migration_client = Boundary()
    prefix = "以下均不适用：" if case == "left_negation" else "普通订单"
    task = stage(client, prefix + "有效订单" * 800)
    assert task["status"] == "verify_warning"
    detail = client.get(f"{ZONE}/documents/{task['doc_id']}").json()["data"]
    diff = next(
        d
        for d in detail["verification_diffs"]
        if d["code"] == code and d["current_range"]["start_offset"]
    )
    assert diff["previous_range"]["end_line"] == diff["current_range"]["start_line"] == 2
    assert diff["previous_range"]["end_offset"] == diff["current_range"]["start_offset"]


def window(first, texts, term, claim, index=0):
    from semantica_agent.modules.documents.batches import Piece

    rows = [dict(line_no=i, section_id="s", text=t) for i, t in enumerate(texts, first)]
    piece = Piece(rows, [])
    anchor = dict(section_id="s", start_line=first + index, end_line=first + index)
    mention = dict(
        normalized_term=term, summary_claim=claim, triage_category="DEFINITIONAL", **anchor
    )
    generated = dict(
        candidates=[dict(term=term, summary=term, **anchor)],
        mentions=[mention],
        pending_verification_items=[],
    )
    verified = Batches().verify_structured_candidates(lines=rows, generated_payload=generated)
    return piece, generated, verified


def test_anchor_checks_interior_sections_in_batch_and_audit():
    from semantica_agent.modules.documents.batches import combine
    from semantica_agent.modules.documents.migrator import audit_dual_model_outputs

    piece, gen, checked = window(1, ["标题", "正文", "附录"], "标题", "正文")
    for item in gen["mentions"] + gen["candidates"]:
        item["end_line"] = 3
    assert not combine([(piece, gen, checked)])[2]
    piece.lines[1]["section_id"] = "other"
    generated, verification, warnings = combine([(piece, gen, checked)])
    assert warnings and not generated["candidates"] and not verification["verified_mentions"]
    result = audit_dual_model_outputs(
        project_id="p",
        project_type="warehouse",
        doc_id="d",
        version_id="v",
        content_sha256="a" * 64,
        parser_version="v2",
        normalized_text="标题\n正文\n附录",
        lines=piece.lines,
        sections=[dict(section_id="s")],
        parser_warnings=[],
        generated_payload=gen,
        verification_payload=checked,
    )
    assert [d["code"] for d in result["verification_diffs"]] == ["ANCHOR_LINE_OUT_OF_RANGE"] * 2


@pytest.mark.parametrize("head", ["正常流程", "否则暂停", "+ 补贴", "however waived"])
def test_window_local_exception_and_seam(head):
    from semantica_agent.modules.documents.batches import combine

    left = window(1, ["费用不含税", "正文", "结尾"], "费用", "费用不含税")
    right = window(4, [head, "确认", "申请"], "流程", "提交申请")
    issues = combine([left, right])[1]["verification_diffs"]
    assert {d["code"] for d in issues} == (
        set() if head == "正常流程" else {"CROSS_BATCH_EXCEPTION"}
    )
    right[2]["boundary_status"] = "warning"
    issues = combine([left, right])[1]["verification_diffs"]
    assert {"BOUNDARY_UNCONFIRMED", "CROSS_BATCH_EXCEPTION"} <= {d["code"] for d in issues}


def test_window_shared_term_requires_governing_exception_but_allows_distinct_claims():
    from semantica_agent.modules.documents.batches import combine

    right = window(4, ["正文", "流程", "费用按月结算"], "费用", "费用按月结算", 2)
    left = window(1, ["费用按日计算", "正文", "流程"], "费用", "费用按日计算")
    assert not combine([left, right])[2]
    unanchored = window(1, ["费用不含税", "正文", "费用按日计算"], "费用", "费用按日计算", 2)
    issues = combine([unanchored, right])[1]["verification_diffs"]
    assert {d["code"] for d in issues} == {"CROSS_BATCH_EXCEPTION"}
    left = window(1, ["费用不含税", "正文", "流程"], "费用", "费用不含税")
    issues = combine([left, right])[1]["verification_diffs"]
    assert {d["code"] for d in issues} == {"CROSS_BATCH_EXCEPTION"}
    right = window(4, ["正文", "流程", "费用不含税，按月结算"], "费用", "费用不含税，按月结算", 2)
    assert not combine([left, right])[2]


def test_window_broad_or_unanchored_governing_exception_without_shared_term_blocks():
    from semantica_agent.modules.documents.batches import combine

    right = window(4, ["正文", "流程", "订单按月结算"], "结算", "订单按月结算", 2)
    broad_left = window(1, ["所有指标均不含测试单", "正文", "结尾"], "口径", "所有指标均不含测试单")
    issues = combine([broad_left, right])[1]["verification_diffs"]
    assert {d["code"] for d in issues} == {"CROSS_BATCH_EXCEPTION"}
    orphan_left = window(1, ["补充例外：不含测试单", "正文", "结尾"], "正文", "正文", 1)
    issues = combine([orphan_left, right])[1]["verification_diffs"]
    assert {d["code"] for d in issues} == {"CROSS_BATCH_EXCEPTION"}


def test_migration_outlives_initial_job_lease(kb):
    from time import sleep

    from semantica_agent.modules.jobs.usecases import run_claimed_job

    client, settings = kb
    item = client.post(
        ZONE + "/documents", files=[("files", ("slow.md", b"# title\nline\nend", "text/markdown"))]
    ).json()["data"]["items"][0]

    class Slow(_FakeDualModelClient):
        def generate_structured_candidates(self, **kw):
            sleep(1.5)
            return super().generate_structured_candidates(**kw)

    assert (
        run_claimed_job(
            client.app.state.engine,
            item["job_id"],
            settings=settings,
            migration_client=Slow(),
            lease_seconds=1,
        )
        == "succeeded"
    )


def test_gateway_allows_slow_reply_and_distinguishes_truncation(monkeypatch):
    import io

    from semantica_agent.modules.documents.migrator import (
        DualModelCallError,
        HttpPlatformDualModelClient,
    )
    from semantica_agent.request_budget import ModelBudget

    observed = []

    def complete(request, timeout):
        observed.append(timeout)
        return io.BytesIO(b'{"choices":[{"finish_reason":"length","message":{"content":"{}"}}]}')

    monkeypatch.setattr("urllib.request.urlopen", complete)
    with pytest.raises(DualModelCallError) as err:
        HttpPlatformDualModelClient().generate_structured_candidates(
            base_url="https://test.invalid",
            api_key="fixture",
            model="demo",
            budget=ModelBudget(window=16000, output=1024, margin=512),
            call_id="trial",
        )
    assert err.value.code == "MIGRATION_MODEL_OUTPUT_LIMIT"
    assert 49 < observed[0] < 120


def test_pre_contract_plan_can_resume_only_its_original_prompt():
    from types import SimpleNamespace

    from semantica_agent.modules.documents import batches
    from semantica_agent.request_budget import ModelBudget

    names = ("g", "v")
    budget = ModelBudget(window=16000, output=1024, margin=512)
    settings = SimpleNamespace(
        platform_model_budgets=dict.fromkeys(names, budget),
        zone_a_model_budgets={},
        zone_a_navigation_context=False,
        zone_a_max_batch_bytes=None,
        zone_a_disable_thinking_models=(),
    )
    args = (
        [dict(line_no=1, text="标题", section_id="s")],
        [dict(title="标题", start_line=1, level=1)],
        "v",
        "sha",
        "url",
    )
    _, historical, _ = batches.migration_plan(
        settings, names, dict(legacy_classify=True), *args, None, False
    )
    _, resumed, _ = batches.migration_plan(settings, names, {}, *args, historical[2], False)
    _, current, _ = batches.migration_plan(settings, names, {}, *args, None, False)
    assert historical == resumed and current[2] != historical[2]
    for phase in ("generate", "verify"):
        old = batches.serialize_request(phase, "m", budget, **resumed[0])
        assert b"legacy_classify" not in old and b"enum/filter" not in old
        assert b"enum/filter" in batches.serialize_request(phase, "m", budget, **current[0])


def test_frozen_guided_navigation_plan_replays_pre_phase_three_prompt():
    from types import SimpleNamespace

    from semantica_agent.modules.documents import batches, notices, references, review
    from semantica_agent.request_budget import ModelBudget

    names = ("g", "v")
    budget = ModelBudget(window=16000, output=1024, margin=512)
    settings = SimpleNamespace(
        platform_model_budgets=dict.fromkeys(names, budget),
        zone_a_model_budgets={},
        zone_a_navigation_context=False,
        zone_a_max_batch_bytes=None,
        zone_a_disable_thinking_models=(),
    )
    lines = [dict(line_no=1, text="标题", section_id="s")]
    args = (lines, [dict(title="标题", start_line=1, level=1)], "v", "sha", "url")
    source = dict(review_notices=[dict(code="NAVIGATION_PREVIEW", start_line=1)])
    guidance = {
        stage: review.LEGACY_GUIDANCE
        + example
        + review.template_guidance(lines)
        + references.RULE
        + notices.LEGACY_RULE
        for stage, example in review.LEGACY_EXAMPLES.items()
    }
    # Frozen pre-Phase-3 guided plan with legacy_classify=True at 5d4baa0.
    digest = "801bc8e9fbcb4e48b1d6b5ef13233a6e90eb0fb6810fe13e3888535424314487"
    _, resumed, _ = batches.migration_plan(settings, names, source, *args, digest, False)
    assert resumed[2] == digest
    assert resumed[0]["legacy_classify"] is True
    assert resumed[0]["review_guidance"] == guidance
    # Ordinary frozen HEAD (5d4baa0) plans replay identically across all window tiers.
    for window, expected_digest in (
        (8000, "afef9e0fbc5a4f63cc6ef58f7fdceaabe42fc4d1e28f6e717b8d3e2e7fb3c7a7"),
        (16000, "136a7f2ac6fffebcb25e4a2d051346f03dbd1043f69cdf50cec446eb5464fe46"),
        (64000, "d30bcf8ef34e374c4c3fbdc0e2f6a044f60dfc6e4f920f343fb792b23fda5518"),
    ):
        sized = SimpleNamespace(
            **{
                **settings.__dict__,
                "platform_model_budgets": dict.fromkeys(
                    names, ModelBudget(window=window, output=1024, margin=512)
                ),
            }
        )
        _, replayed, _ = batches.migration_plan(sized, names, source, *args, expected_digest, False)
        assert replayed[2] == expected_digest


def test_historical_profile_keeps_plan_digest_stable_for_overview_hints():
    from semantica_agent.modules.documents import batches
    from semantica_agent.request_budget import ModelBudget

    names = ("g", "v")
    budget = ModelBudget(window=16000, output=1024, margin=512)
    models = [batches.Model(name, budget) for name in names]
    lines = [
        dict(line_no=1, text="# 指标：销售额", section_id="s"),
        dict(
            line_no=2,
            text="> 变体 1 个 | 来源看板: `board_a` | 生成: 2026-01-01 09:00",
            section_id="s",
        ),
    ]
    sections = [dict(title="销售额", start_line=1, level=1)]
    first = batches.plan_for_task(
        {},
        lines,
        sections,
        "v",
        "sha",
        "url",
        models,
        None,
        historical_profile=True,
        navigation_context=True,
    )
    replay = batches.plan_for_task(
        {},
        lines,
        sections,
        "v",
        "sha",
        "url",
        models,
        first[2],
        historical_profile=True,
        navigation_context=True,
    )
    assert replay == first
    assert first[0]["anchor_rule"] == batches.F8A4D1E_SOURCE_RULE


def test_frozen_plan_preserves_original_instructions():
    from semantica_agent.modules.documents import batches
    from semantica_agent.request_budget import ModelBudget

    models = [
        batches.Model(name, ModelBudget(window=16000, output=1024, margin=512))
        for name in ("g", "v")
    ]
    lines = [dict(line_no=1, text="标题", section_id="s")]
    sections = [dict(title="标题", start_line=1, level=1)]
    source = {"filename": "input.md"}
    pieces = batches.plan(source, lines, sections, *models)
    old = batches.plan_digest(source, "v", "sha", "url", models, pieces)
    args = (source, lines, sections, "v", "sha", "url", models)
    assert batches.plan_for_task(*args, old) == (source, pieces, old)
    flat = dict(source, anchor_rule=batches.ANCHOR_RULE)
    prior = batches.plan_digest(flat, "v", "sha", "url", models, pieces)
    assert batches.plan_for_task(*args, prior) == (flat, pieces, prior)
    current = batches.plan_for_task(*args, None)
    assert current[2] not in (old, prior)
    assert batches.plan_for_task(*args, current[2]) == current


def test_retry_first_generation_limit_replans_without_partial_results(kb):
    from semantica_agent.modules.documents.migrator import DualModelCallError

    class Limited(_FakeDualModelClient):
        def generate_structured_candidates(self, **kwargs):
            raise DualModelCallError(
                stage="generate", code="MIGRATION_MODEL_OUTPUT_LIMIT", message="limit"
            )

    client, settings = kb
    gateway = client.app.state.zone_a_migration_client
    client.app.state.zone_a_migration_client = Limited()
    task = stage(client)
    assert task["error_code"] == "MIGRATION_MODEL_OUTPUT_LIMIT"
    url = f"{ZONE}/migration-tasks/{task['task_id']}"
    client.app.state.zone_a_migration_client = gateway
    retry = client.post(url + "/retry").json()["data"]
    assert retry["batches"] == []
    assert client.post(url + "/run").json()["data"]["stage"] == "staged_candidate"
    assert len(gateway.generate_calls) == 1


def test_text_pending_items_survive_both_stages_and_block_publication(kb, monkeypatch):
    import io
    import json

    from semantica_agent.modules.documents.migrator import HttpPlatformDualModelClient

    client, _ = kb
    gateway = client.app.state.zone_a_migration_client

    def complete(request, **_):
        data = json.loads(json.loads(request.data)["messages"][1]["content"])
        if "generated_payload" not in data:
            reply = gateway.generate_structured_candidates(**data)
            reply["pending_verification_items"] = ["缺少适用范围", {"reason": "口径冲突"}]
        else:
            reply = gateway.verify_structured_candidates(**data)
            reply["pending_verification_items"] = ["需人工核验"]
        return io.BytesIO(
            json.dumps({"choices": [{"message": {"content": json.dumps(reply)}}]}).encode()
        )

    monkeypatch.setattr("urllib.request.urlopen", complete)
    client.app.state.zone_a_migration_client = HttpPlatformDualModelClient()
    task = stage(client)
    assert task["status"] == "verify_warning"
    detail = client.get(f"{ZONE}/documents/{task['doc_id']}").json()["data"]
    assert detail["pending_verification_items"] == [
        {"reason": "缺少适用范围"},
        {"reason": "口径冲突"},
        {"reason": "需人工核验"},
    ]


def test_compact_verifier_upgrade_preserves_exact_generation_request():
    from semantica_agent.modules.documents import batches
    from semantica_agent.request_budget import ModelBudget

    budget = ModelBudget(window=16000, output=1024, margin=512)
    models = [batches.Model(name, budget) for name in ("g", "v")]
    lines = [dict(line_no=1, text="标题", section_id="s")]
    sections = [dict(title="标题", start_line=1, level=1)]
    original = dict(anchor_rule=batches.COMPACT_RULE)
    pieces = batches.plan(original, lines, sections, *models)
    digest = batches.plan_digest(original, "v", "sha", "url", models, pieces)
    args = ({}, lines, sections, "v", "sha", "url", models, digest)
    assert batches.plan_for_task(*args) == (original, pieces, digest)
    updated, windows, revised = batches.plan_for_task(*args, renew_verifier=True)
    assert revised != digest and pieces == windows
    assert batches.serialize_request("generate", "g", budget, **original) == (
        batches.serialize_request("generate", "g", budget, **updated)
    )
    assert b"summary_claim" in batches.serialize_request("verify", "v", budget, **updated)


def test_metadata_navigation_is_context_and_frozen_requests_stay_identical(monkeypatch):
    from semantica_agent.modules.documents import batches
    from semantica_agent.request_budget import ModelBudget

    budget = ModelBudget(window=64000, output=8192, margin=1024)
    models = [batches.Model(name, budget) for name in ("g", "v")]
    lines = [dict(line_no=1, text="| [定义](variant.md) |", section_id="s")]
    sections = [dict(title="目录", start_line=1, level=1)]
    source = dict(filename="overview.md")
    prior = dict(source, anchor_rule=batches.VERIFY_RULE)
    pieces = batches.plan(prior, lines, sections, *models)
    digest = batches.plan_digest(prior, "v", "sha", "url", models, pieces)
    args = (source, lines, sections, "v", "sha", "url", models)
    assert batches.plan_for_task(*args, digest) == (prior, pieces, digest)
    opts = dict(navigation_context=True)
    assert batches.plan_for_task(*args, digest, **opts) == (prior, pieces, digest)
    new, windows, current = batches.plan_for_task(*args, None, **opts)
    assert current != digest and windows == pieces
    for phase in ("generate", "verify"):
        payload = batches.serialize_request(phase, "m", budget, **windows[0].payload(new))
        assert b"navigation" in payload and b"SCENARIO_CONTEXT" in payload
        assert b"contradictions" in payload and b"pending" in payload
    assert batches.plan_for_task(*args, current, **opts) == (new, windows, current)
    from semantica_agent.modules.documents import migrator

    monkeypatch.setattr(migrator, "COMPACT_RULE", migrator.COMPACT_RULE + " changed")
    assert batches.plan_for_task(*args, current, **opts)[2] != current


def test_opt_in_generation_limits_dense_lines_without_changing_the_old_plan():
    from semantica_agent.modules.documents import batches
    from semantica_agent.request_budget import ModelBudget

    budget = ModelBudget(window=128000, output=8192, margin=8192)
    models = [batches.Model(name, budget) for name in ("g", "v")]
    lines = [
        dict(line_no=n, text=f"规则{n}：排除未支付订单", section_id="s") for n in range(1, 141)
    ]
    sections = [dict(title="定义", start_line=1, level=1)]
    args = ({}, lines, sections, "v", "sha", "url", models)
    prior = batches.plan_for_task(*args, None)
    assert len(prior[1]) == 1
    verifier_only = batches.plan_for_task(*args, None, disable_thinking_models={"v"})
    assert verifier_only[2] != prior[2]
    assert batches.serialize_request("generate", "g", budget, **prior[0]) == (
        batches.serialize_request("generate", "g", budget, **verifier_only[0])
    )
    assert b'"thinking"' in batches.serialize_request("verify", "v", budget, **verifier_only[0])
    opts = dict(max_batch_bytes=8192)
    assert batches.plan_for_task(*args, prior[2], **opts) == prior
    current = batches.plan_for_task(*args, None, **opts)
    assert len(current[1]) > 1
    assert [row for piece in current[1] for row in piece.lines] == lines
    assert batches.plan_for_task(*args, current[2], **opts) == current


def test_renew_only_verifier_thinking_preserves_frozen_generation():
    from semantica_agent.modules.documents import batches
    from semantica_agent.request_budget import ModelBudget

    budget = ModelBudget(window=64000, output=8192, margin=1024)
    models = [batches.Model(name, budget) for name in ("g", "v")]
    lines = [dict(line_no=1, text="定义", section_id="s")]
    sections = [dict(title="定义", start_line=1, level=1)]
    args = ({}, lines, sections, "v", "sha", "url", models)
    prior = batches.plan_for_task(*args, None)
    flags = dict(disable_thinking_models={"v", "g"})
    assert batches.plan_for_task(*args, prior[2], **flags) == prior
    updated = batches.plan_for_task(*args, prior[2], renew_verifier=True, **flags)
    assert updated[0]["disable_thinking_models"] == ["v"]
    assert updated[2] != prior[2] and updated[1] == prior[1]
    assert batches.plan_for_task(*args, updated[2], **flags) == updated
    models[1] = models[0]
    shared = batches.plan_for_task(*args, None)
    assert batches.plan_for_task(*args, shared[2], renew_verifier=True, **flags) == shared


def test_single_batch_retry_keeps_generation_receipt_when_verifier_opts_out(kb):
    client, settings = kb
    gateway = client.app.state.zone_a_migration_client = Batches()
    gateway.fail_verify = True
    task = stage(client, "订单已出票")
    assert task["batches"][0]["stage"] == "verify_failed"
    url = f"{ZONE}/migration-tasks/{task['task_id']}"
    settings.zone_a_disable_thinking_models = set(settings.platform_model_budgets)
    gateway.fail_verify = False
    assert client.post(url + "/retry").status_code == 200
    done = client.post(url + "/run").json()["data"]
    assert done["stage"] == "staged_candidate"
    assert len(gateway.generate_calls) == 1 and len(gateway.verify_calls) == 2
    assert gateway.verify_calls[-1]["disable_thinking_models"] == ["qwen-max"]


def _migration_limits(settings):
    from semantica_agent.request_budget import ModelBudget

    settings.zone_a_model_budgets = {
        name: ModelBudget(window=1_000_000, output=output, margin=8192)
        for name, output in [("qwen-plus", 393216), ("qwen-max", 131072)]
    }
    settings.zone_a_retry_low_effort_models = {"qwen-max"}


@pytest.mark.parametrize("phase", ["generate", "verify"])
@pytest.mark.parametrize("persistent", [False, True])
def test_migration_limits_and_bounded_recovery(kb, phase, persistent):
    from semantica_agent.modules.documents.migrator import DualModelCallError

    client, settings = kb
    _migration_limits(settings)
    gateway = client.app.state.zone_a_migration_client = Batches()
    calls = []
    method = phase + "_structured_candidates"
    complete = getattr(gateway, method)

    def capped(**kwargs):
        calls.append(kwargs)
        if persistent or len(calls) == 1:
            raise DualModelCallError(
                stage=phase, code="MIGRATION_MODEL_OUTPUT_LIMIT", message="length"
            )
        return complete(**kwargs)

    setattr(gateway, method, capped)
    task = stage(client, "订单已出票\n" * 80)
    assert 2 <= len(calls) <= 5
    assert len({c["call_id"] for c in calls}) == len(calls)
    assert calls[0]["budget"].output == (393216 if phase == "generate" else 131072)
    if phase == "verify":
        assert len(gateway.generate_calls) == 1
        assert calls[1]["generated_payload"] == calls[0]["generated_payload"]
        assert calls[1]["retry_low_effort"] is True
    else:
        assert len(calls[1]["lines"]) < len(calls[0]["lines"])
        if not persistent:
            assert [r for c in calls[1:] for r in c["lines"]] == calls[0]["lines"]
    if persistent:
        assert len(calls) == 2 and task["error_code"] == "MIGRATION_MODEL_OUTPUT_LIMIT"
        setattr(gateway, method, complete)
        url = f"{ZONE}/migration-tasks/{task['task_id']}"
        assert client.post(url + "/retry").status_code == 200
        assert client.post(url + "/run").json()["data"]["stage"] == "staged_candidate"
    else:
        assert task["stage"] == "staged_candidate"


def test_migration_limits_preserve_legacy_receipt(kb):
    client, settings = kb
    gateway = client.app.state.zone_a_migration_client = Batches()
    gateway.fail_verify = True
    task = stage(client)
    _migration_limits(settings)
    gateway.fail_verify = False
    url = f"{ZONE}/migration-tasks/{task['task_id']}"
    assert client.post(url + "/retry").status_code == 200
    assert client.post(url + "/run").json()["data"]["stage"] == "staged_candidate"
    assert len(gateway.generate_calls) == 1
    assert gateway.verify_calls[-1]["budget"] == settings.platform_model_budgets["qwen-max"]


def test_migration_deployment_sends_official_limits_and_only_retries_known_length(kb, monkeypatch):
    import io
    import json
    from pathlib import Path

    import yaml

    from semantica_agent.modules.documents.migrator import HttpPlatformDualModelClient
    from semantica_agent.request_budget import ModelBudget

    client, settings = kb
    profile = Path(__file__).resolve().parents[2] / "deploy/k8s/base/configmap.yaml"
    config = yaml.safe_load(profile.read_text())["data"]
    limits = json.loads(config["SEMANTICA_ZONE_A_MODEL_BUDGETS"])
    settings.zone_a_model_budgets = {
        "qwen-plus": ModelBudget(**limits["deepseek-v4.1-flash#claude"]),
        "qwen-max": ModelBudget(**limits["glm-5.3-flash#claude"]),
    }
    settings.zone_a_disable_thinking_models = {"qwen-plus", "qwen-max"}
    settings.zone_a_retry_low_effort_models = {"qwen-max"}
    fake = client.app.state.zone_a_migration_client
    requests = []

    def complete(request, **_):
        body = json.loads(request.data)
        requests.append(body)
        data = json.loads(body["messages"][1]["content"])
        assert "retry_low_effort" not in data
        if len(requests) == 2:
            return io.BytesIO(b'{"choices":[{"finish_reason":"length"}]}')
        reply = (
            fake.generate_structured_candidates
            if len(requests) == 1
            else fake.verify_structured_candidates
        )(**data)
        return io.BytesIO(
            json.dumps(
                dict(choices=[dict(message=dict(content=json.dumps(reply)), finish_reason="stop")])
            ).encode()
        )

    monkeypatch.setattr("urllib.request.urlopen", complete)
    client.app.state.zone_a_migration_client = HttpPlatformDualModelClient()
    assert stage(client)["stage"] == "staged_candidate"
    assert [b["max_tokens"] for b in requests] == [393216, 131072, 131072]
    assert requests[0]["thinking"] == {"type": "disabled"}
    assert requests[1].pop("thinking") == {"type": "disabled"}
    assert requests[2] == dict(requests[1], reasoning_effort="low")


@pytest.mark.parametrize("conflict", [False, True])
def test_verified_direct_anchor_is_checked_against_document(kb, conflict):
    client, _ = kb

    class Nested(Batches):
        def verify_structured_candidates(self, **kwargs):
            result = super().verify_structured_candidates(**kwargs)
            item = dict(result["verified_mentions"][0])
            item["direct"] = {k: item.pop(k) for k in ("section_id", "start_line", "end_line")}
            if conflict:
                item["start_line"] = 99999
            result["verified_mentions"] = [item]
            return result

    client.app.state.zone_a_migration_client = Nested()
    task = stage(client)
    assert task["stage"] == ("verify_warning" if conflict else "staged_candidate")
    detail = client.get(f"{ZONE}/documents/{task['doc_id']}").json()["data"]
    assert len(detail["mentions"]) == (0 if conflict else 1)


def test_review_reasons_are_readable_unique_and_still_block_publication(kb):
    client, _ = kb

    class Mixed(Batches):
        def generate_structured_candidates(self, **kwargs):
            result = super().generate_structured_candidates(**kwargs)
            result["pending_verification_items"] = [dict(item="口径冲突", start_line=1)]
            return result

        def verify_structured_candidates(self, **kwargs):
            result = super().verify_structured_candidates(**kwargs)
            result["verification_diffs"] = ["缺字段", {"detail": "未覆盖例外"}]
            result["pending_verification_items"] = [
                dict(start_line=1, item="口径冲突"),
                dict(start_line=2, item="口径冲突"),
            ]
            return result

    client.app.state.zone_a_migration_client = Mixed()
    task = stage(client)
    assert task["stage"] == "verify_warning"
    detail = client.get(f"{ZONE}/documents/{task['doc_id']}").json()["data"]
    diffs = detail["verification_diffs"]
    assert [d["message"] for d in diffs] == ["缺字段", "未覆盖例外"]
    assert [i["start_line"] for i in detail["pending_verification_items"]] == [1, 2]
    assert all(i["reason"] == "口径冲突" for i in detail["pending_verification_items"])


def test_new_migration_prompt_separates_context_from_definitions(kb, monkeypatch):
    import io
    import json

    from semantica_agent.modules.documents.migrator import HttpPlatformDualModelClient

    client, settings = kb
    _migration_limits(settings)
    fake = client.app.state.zone_a_migration_client
    instructions = []

    def complete(request, **_):
        body = json.loads(request.data)
        instructions.append(body["messages"][0]["content"])
        data = json.loads(body["messages"][1]["content"])
        result = (
            fake.generate_structured_candidates
            if len(instructions) == 1
            else fake.verify_structured_candidates
        )(**data)
        return io.BytesIO(
            json.dumps(
                dict(choices=[dict(message=dict(content=json.dumps(result)), finish_reason="stop")])
            ).encode()
        )

    monkeypatch.setattr("urllib.request.urlopen", complete)
    client.app.state.zone_a_migration_client = HttpPlatformDualModelClient()
    assert stage(client)["stage"] == "staged_candidate"
    for prompt in instructions:
        assert "variant_NNN.md" not in prompt and "<time>" not in prompt
        assert "占位符" in prompt and "链接" in prompt
        assert "SKIP_DISTILL" in prompt and "conflicts" in prompt
        assert '{"section_id":' in prompt
        for field in (
            "statement_type",
            "mention_role",
            "business_domain",
            "applicable_scope",
            "effective_from",
            "effective_to",
        ):
            assert f'"{field}":' in prompt
        assert "enum/filter" in prompt


def test_explicit_review_retry_reextracts_current_version_and_fences_old_job(kb):
    client, settings = kb
    _migration_limits(settings)
    fake = client.app.state.zone_a_migration_client
    fake.force_temporal_warning = True
    old = stage(client)
    assert old["stage"] == "verify_warning"
    url = f"{ZONE}/migration-tasks/{old['task_id']}"
    fake.force_temporal_warning = False
    fresh = client.post(url + "/retry").json()["data"]
    assert fresh["task_id"] != old["task_id"] and fresh["stage"] == "queued"
    assert fresh["version_id"] == old["version_id"]
    assert client.post(url + "/retry").status_code == 409
    assert client.post(url + "/run").json()["data"]["stale_ignored"]
    done = client.post(f"{ZONE}/migration-tasks/{fresh['task_id']}/run").json()["data"]
    assert done["stage"] == "staged_candidate"
    assert len(fake.generate_calls) == len(fake.verify_calls) == 2
    detail = client.get(f"{ZONE}/documents/{old['doc_id']}").json()["data"]
    assert detail["latest_task"]["task_id"] == fresh["task_id"]


def test_boolean_direct_flag_does_not_replace_flat_location(kb):
    client, _ = kb

    class Flat(Batches):
        def verify_structured_candidates(self, **kwargs):
            result = super().verify_structured_candidates(**kwargs)
            result["verified_mentions"] = [dict(result["verified_mentions"][0], direct=True)]
            return result

    client.app.state.zone_a_migration_client = Flat()
    assert stage(client)["stage"] == "staged_candidate"


@pytest.mark.parametrize("conflict", [False, True])
def test_real_gateway_term_alias_is_canonical_before_verification(kb, conflict):
    client, _ = kb

    class Alias(Batches):
        def generate_structured_candidates(self, **kwargs):
            result = super().generate_structured_candidates(**kwargs)
            m = result["mentions"][0]
            m["term"] = m.pop("normalized_term")
            if conflict:
                m["normalized_term"] = "另一指标"
            return result

    fake = client.app.state.zone_a_migration_client = Alias()
    task = stage(client)
    if conflict:
        assert task["error_code"] == "INVALID_MENTION"
        assert not fake.verify_calls
    else:
        assert task["stage"] == "staged_candidate"
        assert fake.verify_calls[0]["generated_payload"]["mentions"][0]["normalized_term"] == "订单"


def test_reviewer_mode_switch_preserves_inflight_verification(kb):
    client, settings = kb
    _migration_limits(settings)
    settings.zone_a_disable_thinking_models = {"qwen-plus"}
    fake = client.app.state.zone_a_migration_client
    fake.fail_verify = True
    task = stage(client)
    url = f"{ZONE}/migration-tasks/{task['task_id']}"
    settings.zone_a_disable_thinking_models = {"qwen-plus", "qwen-max"}
    fake.fail_verify = False
    assert client.post(url + "/retry").status_code == 200
    assert client.post(url + "/run").json()["data"]["stage"] == "staged_candidate"
    assert len(fake.generate_calls) == 1
    assert fake.verify_calls[-1]["disable_thinking_models"] == ["qwen-plus"]


def test_review_template_is_pinned_to_original_lines_without_suppressing_conflicts(kb):
    client, settings = kb
    _migration_limits(settings)
    fake = client.app.state.zone_a_migration_client
    text = (
        "\n## 变体对比（消歧用，一次读全）\n"
        "| [variant_001](variant_001.md) | fp_deadbeef | SUM(...) |\n"
        "## 置信度\n- 表达式归一化可能丢失边界情况\n"
        "| event_date >= '<time>' | 时间筛选(值仅示例) |\n"
        "- 表达式归一化可能丢失边界情况，退票是否扣减有冲突"
    )
    stage(client, text)
    for call in [fake.generate_calls[0], fake.verify_calls[0]]:
        for prompt in call["review_guidance"].values():
            assert "导航预览行=[4]" in prompt
            assert "来源声明行=[6]" in prompt
            assert "动态参数行=[7]" in prompt
            assert "fp_deadbeef" not in prompt
        assert "退票是否扣减有冲突" in call["lines"][7]["text"]


@pytest.mark.parametrize("business", [False, True])
def test_template_note_never_makes_an_effective_definition(kb, business):
    client, _ = kb
    note = "生成时间：2026-10-01 06:30"
    if business:
        note += "，下期起改为按净额结算"

    class Note(Batches):
        def generate_structured_candidates(self, **kwargs):
            result = super().generate_structured_candidates(**kwargs)
            row = next(r for r in kwargs["lines"] if r["text"] == "- " + note)
            for key in ("mentions", "candidates"):
                result[key][0].update(
                    section_id=row["section_id"], start_line=row["line_no"], end_line=row["line_no"]
                )
            result["mentions"][0].update(
                triage_category="DISCUSSION_OR_TEMPORAL", summary_claim=note
            )
            return result

    client.app.state.zone_a_migration_client = Note()
    task = stage(client, "\n## 文件信息\n- " + note)
    detail = client.get(f"{ZONE}/documents/{task['doc_id']}").json()["data"]
    if business:
        assert task["stage"] == "verify_warning"
    else:
        assert detail["mentions"][0]["triage_category"] == "SKIP_DISTILL"
        assert task["stage"] == "staged_candidate"


@pytest.mark.parametrize(
    "domain,link,param",
    [
        ("仓储库存", "inventory/policy.md", "{{location}}"),
        ("员工假勤", "calendar.docx", "${shift}"),
        ("零售促销", "pricing.pdf", "<region>"),
    ],
)
def test_review_across_domains_with_standard_platform_config(kb, domain, link, param):
    client, _ = kb
    fake = client.app.state.zone_a_migration_client
    stage(
        client,
        f"\n## {domain}\n| [详情]({link}) | 适用条件… |\n"
        f"生成时间：2026-10-01 06:30\n输入参数 {param}\n"
        "生效时间：2026-10-01，例外规则仍有冲突",
    )
    for call in [fake.generate_calls[0], fake.verify_calls[0]]:
        for prompt in call["review_guidance"].values():
            assert "导航预览行=[4]" in prompt
            assert "来源声明行=[5]" in prompt
            assert "动态参数行=[6]" in prompt
            assert domain not in prompt and link not in prompt and param not in prompt
            assert "variant_" not in prompt and "QuickBI" not in prompt
        assert "例外规则仍有冲突" in call["lines"][6]["text"]


@pytest.mark.parametrize("phase", ["generate", "verify"])
@pytest.mark.parametrize("persistent", [False, True])
def test_invalid_json_retry_is_bounded_and_reuses_prior_stage(kb, phase, persistent):
    from semantica_agent.modules.documents.migrator import DualModelCallError

    client, _ = kb
    calls = []

    class Broken(Batches):
        def invoke(self, name, method, kwargs):
            calls.append((name, kwargs["call_id"]))
            if name == phase and (persistent or sum(s == name for s, _ in calls) == 1):
                raise DualModelCallError(
                    stage=name, code="MIGRATION_MODEL_INVALID_JSON", message="invalid JSON"
                )
            return method(**kwargs)

        def generate_structured_candidates(self, **kwargs):
            return self.invoke("generate", super().generate_structured_candidates, kwargs)

        def verify_structured_candidates(self, **kwargs):
            return self.invoke("verify", super().verify_structured_candidates, kwargs)

    client.app.state.zone_a_migration_client = Broken()
    task = stage(client)
    expected = ["generate", phase]
    if not persistent or phase == "verify":
        expected.append("verify")
    assert [s for s, _ in calls] == expected
    assert len({i for _, i in calls}) == len(calls)
    if persistent:
        assert task["error_code"] == "MIGRATION_MODEL_INVALID_JSON"
    else:
        assert task["stage"] == "staged_candidate"


@pytest.mark.parametrize("timeout_second", [True, False])
def test_invalid_json_allowance_is_shared_across_http_stages(kb, monkeypatch, timeout_second):
    import io
    import json
    import urllib.error

    from semantica_agent.modules.documents.migrator import HttpPlatformDualModelClient

    client, _ = kb
    gateway = client.app.state.zone_a_migration_client
    ids = []

    def complete(request, **_):
        ids.append(request.get_header("X-request-id"))
        content = "{"
        if len(ids) == 2:
            if timeout_second:
                raise urllib.error.HTTPError(request.full_url, 504, "Gateway Timeout", {}, None)
            data = json.loads(json.loads(request.data)["messages"][1]["content"])
            content = json.dumps(gateway.generate_structured_candidates(**data))
        return io.BytesIO(
            json.dumps(
                dict(choices=[dict(message=dict(content=content), finish_reason="stop")])
            ).encode()
        )

    monkeypatch.setattr("urllib.request.urlopen", complete)
    client.app.state.zone_a_migration_client = HttpPlatformDualModelClient()
    task = stage(client)
    assert all(ids) and len(set(ids)) == len(ids)
    if timeout_second:
        assert len(ids) == 2
        assert task["error_code"] == "MODEL_RESULT_UNKNOWN"
        assert task["outstanding_call_id"] == ids[-1]
        assert client.post(f"{ZONE}/migration-tasks/{task['task_id']}/retry").status_code == 409
    else:
        assert len(ids) == 3
        assert task["error_code"] == "MIGRATION_MODEL_INVALID_JSON"
        assert not task["outstanding_call_id"]


@pytest.mark.parametrize("case", ["resolved", "wrong", "unanswered", "conflict", "missing"])
def test_reference_check_requires_exact_project_evidence_and_independent_answer(kb, case):
    client, settings = kb
    _migration_limits(settings)
    target = stage(client, filename="detail.md")

    class Reference(Batches):
        def generate_structured_candidates(self, **kwargs):
            result = super().generate_structured_candidates(**kwargs)
            result["pending_verification_items"] = [{"reason": "link_exists", "proof": 1}]
            if case == "conflict":
                result["pending_verification_items"].append({"reason": "两条规则互相冲突"})
            return result

        def verify_structured_candidates(self, **kwargs):
            result = super().verify_structured_candidates(**kwargs)
            if case != "unanswered":
                result["confirmed_proofs"] = [2 if case == "wrong" else 1]
            return result

    fake = client.app.state.zone_a_migration_client = Reference()
    link = "absent.md" if case == "missing" else "detail.md"
    task = stage(client, f"[详情]({link})")
    checks = fake.generate_calls[0].get("reference_checks", [])
    if case == "missing":
        assert not checks
    else:
        assert checks[0]["version"] == target["version_id"]
        assert checks == fake.verify_calls[0]["reference_checks"]
    assert task["stage"] == ("staged_candidate" if case == "resolved" else "verify_warning")


def test_parameter_check_does_not_clear_semantic_uncertainty(kb):
    client, settings = kb
    _migration_limits(settings)

    class Parameters(Batches):
        def generate_structured_candidates(self, **kwargs):
            result = super().generate_structured_candidates(**kwargs)
            result["pending_verification_items"] = [
                {"reason": "parameter_marker", "proof": 1, "detail": "币种未定义"}
            ]
            return result

        def verify_structured_candidates(self, **kwargs):
            result = super().verify_structured_candidates(**kwargs)
            result["confirmed_proofs"] = [1]
            return result

    fake = client.app.state.zone_a_migration_client = Parameters()
    task = stage(client, "金额单位 {{currency}}。 [外部](https://example.org/a.md)")
    assert fake.generate_calls[0]["reference_checks"] == [
        {"reason": "parameter_marker", "proof": 1, "line": 2, "marker": "{{currency}}"}
    ]
    assert task["stage"] == "verify_warning"


def test_cross_document_preview_only_marks_exact_extension(kb):
    client, settings = kb
    _migration_limits(settings)
    stage(client, "可用数量减去冻结数量后再减去预留量", filename="detail.md")
    fake = client.app.state.zone_a_migration_client = Batches()
    stage(client, "\n[详情](detail.md) | 可用数量减去冻结数量…\n范围 <period>")
    checks = fake.generate_calls[0]["reference_checks"]
    assert checks[0]["extension_line"] == 2
    assert checks[1]["marker"] == "<period>"
    assert "减去预留量" not in str(checks)


@pytest.mark.parametrize("mode", ["navigation", "conflict", "misclassified", "independent"])
def test_preview_notices_keep_business_conflicts_blocking(kb, mode):
    client, settings = kb
    _migration_limits(settings)
    stage(client, "库存可用量扣减冻结数量及在途占用", filename="stock.md")

    class Preview(Batches):
        def generate_structured_candidates(self, **kwargs):
            gen = super().generate_structured_candidates(**kwargs)
            if mode == "misclassified":
                for field in ("mentions", "candidates"):
                    gen[field][0].update(
                        start_line=4, end_line=4, section_id=kwargs["lines"][3]["section_id"]
                    )
            if mode == "conflict":
                gen["pending_verification_items"] = [
                    dict(reason="冻结库存口径冲突", start_line=4, end_line=4, severity="info")
                ]
            return gen

    client.app.state.zone_a_migration_client = Preview()
    heading = "核算规则" if mode == "independent" else "导航目录"
    task = stage(client, f"\n## {heading}\n| [库存](stock.md) | 库存可用量扣减冻结数量… |")
    detail = client.get(f"{ZONE}/documents/{task['doc_id']}").json()["data"]
    notices = detail.get("review_notices", [])
    if mode == "independent":
        assert not any(x["code"] == "NAVIGATION_PREVIEW" for x in notices)
        return
    assert any(x["code"] == "NAVIGATION_PREVIEW" and x["start_line"] == 4 for x in notices)
    if mode == "navigation":
        assert task["stage"] == "staged_candidate"
    else:
        assert task["stage"] == "verify_warning"
        if mode == "conflict":
            assert detail["pending_verification_items"][0]["reason"] == "冻结库存口径冲突"


def test_review_front_matter_is_not_an_effective_date(kb):
    client, _ = kb
    md = '---\nstatus: reviewing\nreview_due: ""\n---\n# 采购\n税率按下单日确定。'
    item = client.post(
        ZONE + "/documents", files=[("files", ("tax.md", md.encode(), "text/markdown"))]
    ).json()["data"]["items"][0]
    client.app.state.zone_a_migration_client = Batches()
    task = client.post(f"{ZONE}/migration-tasks/{item['task_id']}/run").json()["data"]
    detail = client.get(f"{ZONE}/documents/{task['doc_id']}").json()["data"]
    assert any(
        i["code"] == "DOCUMENT_REVIEW" and i["start_line"] == 2
        for i in detail.get("review_notices", [])
    )
    assert task["stage"] == "staged_candidate"


def test_linked_excerpt_is_untrusted_context_never_an_independent_definition(kb):
    client, settings = kb
    _migration_limits(settings)
    target = stage(
        client,
        "\n## 请假审批\n审批记录使用工作日。\n## 年度结算\n匿名无关段落。",
        filename="leave.md",
    )
    fake = client.app.state.zone_a_migration_client = Batches()
    stage(client, "\n按[请假细则](leave.md)中的请假审批要求确认。")
    for call in [fake.generate_calls[0], fake.verify_calls[0]]:
        excerpts = call.get("linked_excerpts", [])
        assert excerpts and excerpts[0]["version"] == target["version_id"]
        assert "审批记录使用工作日" in str(excerpts)
        assert "匿名无关段落" not in str(excerpts)
        assert "审批记录使用工作日" not in str(call["review_guidance"])
        assert "审批记录使用工作日" not in str(call["lines"])


def test_separate_references_keep_both_relevant_sections_in_same_document(kb):
    client, settings = kb
    _migration_limits(settings)
    stage(
        client,
        "\n## 领用流程\n工单登记。\n## 返库流程\n按批号登记。\n## 无关主题\n忽略本段。",
        filename="stock.md",
    )
    fake = client.app.state.zone_a_migration_client = Batches()
    stage(client, "\n领用流程参考[库存](stock.md)。\n返库流程参考[库存](stock.md)。")
    excerpts = fake.verify_calls[0].get("linked_excerpts", [])
    assert [(r["line"], r["start_line"]) for r in excerpts] == [(3, 3), (4, 5)]
    assert "忽略本段" not in str(excerpts)


@pytest.mark.parametrize("case", ["blank", "missing", "overlap", "reversed", "offset", "boolean"])
def test_disjoint_review_ranges_must_account_for_each_source_line(kb, case):
    from semantica_agent.request_budget import ModelBudget

    client, settings = kb
    settings.platform_model_budgets["qwen-max"] = ModelBudget(window=7000, output=1024, margin=512)

    class Ranges(Batches):
        def verify_structured_candidates(self, **kwargs):
            result = super().verify_structured_candidates(**kwargs)
            if len(self.verify_calls) == 1:
                (span,) = result["covered_ranges"]
                assert span["end_line"] > 3
                left = dict(span, end_line=2)
                right = dict(span, start_line=4)
                if case == "missing":
                    left["end_line"] = 1
                if case == "overlap":
                    right["start_line"] = 2
                if case == "offset":
                    left["end_offset"] = 0
                if case == "boolean":
                    left["start_line"] = True
                result["covered_ranges"] = [right, left] if case == "reversed" else [left, right]
            return result

    client.app.state.zone_a_migration_client = Ranges()
    task = stage(client, "\n\n|ISSUED|已出票|\n## 对照\n" + "|ISSUED|已出票|\n" * 36)
    assert len(task["batches"]) > 1
    detail = client.get(f"{ZONE}/documents/{task['doc_id']}").json()["data"]
    codes = [d["code"] for d in detail["verification_diffs"]]
    assert ("SOURCE_COVERAGE_MISMATCH" in codes) == (case != "blank")
    assert (task["stage"] == "staged_candidate") == (case == "blank")


def test_review_request_supplies_physical_scope_and_incremental_feedback(kb, monkeypatch):
    import io
    import json

    from semantica_agent.modules.documents.migrator import HttpPlatformDualModelClient

    client, settings = kb
    _migration_limits(settings)
    fake = Batches()
    requests = []

    def complete(request, **_):
        messages = json.loads(request.data)["messages"]
        payload = json.loads(messages[1]["content"])
        requests.append((messages[0]["content"], payload))
        result = (
            fake.verify_structured_candidates
            if "generated_payload" in payload
            else fake.generate_structured_candidates
        )(**payload)
        return io.BytesIO(
            json.dumps(
                dict(choices=[dict(message=dict(content=json.dumps(result)), finish_reason="stop")])
            ).encode()
        )

    monkeypatch.setattr("urllib.request.urlopen", complete)
    client.app.state.zone_a_migration_client = HttpPlatformDualModelClient()
    assert stage(client, "\n\n生效区间由参数 ${period} 指定。")["stage"] == "staged_candidate"
    (generate, source), (verify, review) = requests
    assert review["review_range"] == dict(
        start_line=1, end_line=5, start_offset=None, end_offset=None
    )
    assert source["review_range"] == review["review_range"]
    assert "运行时取值" in generate and "列血缘" in generate
    assert "新增" in verify and "review_range" in verify
    assert "${period}" not in generate + verify


def test_other_piece_column_is_context_only_for_literal_mentions():
    from semantica_agent.modules.documents import batches

    fact = dict(
        reason="column_exists",
        line=1,
        table="hive.air_dw.orders",
        column="net_amt",
        batch="test-batch",
        proof=1,
    )
    source = dict(reference_checks=[fact], review_protocol="physical-scope-v1")
    piece = batches.Piece([dict(line_no=7, text="SUM(net_amt)")], [])
    payload = piece.payload(source)
    assert payload["reference_checks"] == []
    assert payload.get("schema_context") == [
        dict(table="hive.air_dw.orders", column="net_amt", table_line=1, mention_line=7)
    ]
    assert "schema_context" not in piece.payload(dict(reference_checks=[fact]))
    for row in (
        dict(text="SUM(net_amt_total)"),
        dict(text="net_amt", start_offset=0, end_offset=7),
    ):
        partial = batches.Piece([dict(line_no=8, **row)], [])
        assert "schema_context" not in partial.payload(source)


def test_frozen_review_identity_includes_cross_piece_guidance(monkeypatch):
    from semantica_agent.modules.documents import batches, review
    from semantica_agent.request_budget import ModelBudget

    fact = dict(
        reason="column_exists",
        line=1,
        table="hive.air_dw.orders",
        column="net_amt",
        batch="test-batch",
        proof=1,
    )
    source = dict(
        review_protocol="physical-scope-v1",
        review_guidance={"generate": "g", "verify": "v"},
        reference_checks=[fact],
    )
    pieces = [
        batches.Piece([dict(line_no=1, text="hive.air_dw.orders")], []),
        batches.Piece([dict(line_no=2, text="SUM(net_amt)")], []),
    ]
    models = [
        batches.Model(n, ModelBudget(window=64000, output=8000, margin=1024)) for n in ("g", "v")
    ]
    args = (source, "md", "hash", "url", models, pieces)
    prior = batches.plan_digest(*args)
    monkeypatch.setattr(review, "SCHEMA_RULE", "新规则")
    assert batches.plan_digest(*args) != prior


@pytest.mark.parametrize(
    "case", ["confirmed", "single", "invalid", "technical", "wrong_line", "unverified", "malformed"]
)
def test_reader_only_asks_about_corroborated_business_choices(kb, case):
    client, settings = kb
    _migration_limits(settings)
    conflict = dict(
        reason="是否计入测试单会改变有效订单数量",
        start_line=2,
        end_line=3,
        decision=dict(
            kind="scope",
            question="有效订单是否计入测试单？",
            first="有效订单需已出票且非测试单",
            second="有效订单包含测试单",
        ),
    )
    if case == "invalid":
        conflict["decision"]["first"] = "不存在的证据"
    if case == "wrong_line":
        conflict["start_line"] = 1
    if case == "technical":
        conflict["decision"]["kind"] = "schema"

    class Conflict(Batches):
        def generate_structured_candidates(self, **kwargs):
            result = super().generate_structured_candidates(**kwargs)
            result["pending_verification_items"] = [conflict, dict(reason="上游列血缘未解析")]
            return result

        def verify_structured_candidates(self, **kwargs):
            result = super().verify_structured_candidates(**kwargs)
            result["status"] = "warning"
            if case != "single":
                result["confirmed_decisions"] = [True] if case == "malformed" else [1]
            if case == "unverified":
                result["verified_mentions"] = []
            result["business_questions"] = [conflict]
            return result

    client.app.state.zone_a_migration_client = Conflict()
    task = stage(client, "\n有效订单包含测试单。")
    assert task["stage"] == "verify_warning" and not task["candidate_manifest_sha256"]
    detail = client.get(f"{ZONE}/documents/{task['doc_id']}").json()["data"]
    assert len(detail["pending_verification_items"]) == 2
    assert task["requires_human_review"] is (case == "confirmed")
    assert detail["requires_human_review"] is (case == "confirmed")
    assert detail.get("business_questions") == (
        [dict(**conflict["decision"], start_line=2, end_line=3, impact=conflict["reason"])]
        if case == "confirmed"
        else []
    )


def test_explicit_calculation_accompanies_aggregate_shorthand_without_inferring_fields(kb):
    client, settings = kb
    _migration_limits(settings)
    gateway = client.app.state.zone_a_migration_client = Batches()
    text = (
        "\n## 计算表达式\n```sql\nSUM(net_amt)\n```\n## 聚合方式\n- 类型: `sum`\n- 聚合: `SUM(...)`"
    )
    task = stage(client, text)
    assert task["stage"] == "staged_candidate"
    assert any(
        fact["reason"] == "aggregate_shorthand"
        for fact in gateway.generate_calls[0]["reference_checks"]
    )
    assert not task["requires_human_review"]
    detail = client.get(f"{ZONE}/documents/{task['doc_id']}").json()["data"]
    assert detail["published_version_id"] is None and detail["business_questions"] == []
    for call in [*gateway.generate_calls, *gateway.verify_calls]:
        assert call.get("formula_context") == [
            dict(
                function="SUM",
                field="net_amt",
                expression="SUM(net_amt)",
                expression_line=5,
                shorthand_line=9,
                heading_line=1,
            )
        ]
    for ambiguous in (
        text + "\n## 计算表达式\n```sql\nSUM(other_amt)\n```",
        text.replace("## 聚合方式", "# 另一个指标"),
        text.replace("SUM(...)", "AVG(...)"),
        text.replace("SUM(net_amt)", "SUM(net_amt + rebate)"),
    ):
        stage(client, ambiguous)
        assert "formula_context" not in gateway.verify_calls[-1]


def test_storage_key_guarantees_do_not_require_a_business_choice():
    from semantica_agent.modules.documents import batches, review

    first = "只是排序列/分桶列，不保证唯一。"
    second = "是订单级别唯一标识，也是本表最核心的关联/去重字段。"
    piece = batches.Piece([dict(line_no=10, text=first), dict(line_no=20, text=second)], [])
    item = dict(
        start_line=10,
        end_line=20,
        reason="影响去重及订单计数结果",
        decision=dict(
            kind="definition", question="是否保证唯一，能否作为去重键？", first=first, second=second
        ),
    )
    result = (
        piece,
        dict(pending_verification_items=[item]),
        dict(status="warning", confirmed_decisions=[1], verified_mentions=[dict(start_line=10)]),
    )
    assert review.business_questions([result]) == []


def _indexed_lines(text):
    return [
        dict(line_no=i, text=value, section_id="s") for i, value in enumerate(text.splitlines(), 1)
    ]


def test_typed_evidence_helpers_detect_only_verified_shapes():
    from types import SimpleNamespace

    from semantica_agent.modules.documents import notices, references, review

    lines = _indexed_lines(
        "# Metric\n```sql\nSUM(net_amt)\n```\n\nSUM(...)\n\n"
        "| status | frequency |\n|---|---|\n| active | 12 |"
    )
    assert review.formula_context(lines) == [
        dict(
            function="SUM",
            field="net_amt",
            expression="SUM(net_amt)",
            expression_line=3,
            shorthand_line=6,
            heading_line=1,
        )
    ]
    facts = references.checks(
        None,
        None,
        SimpleNamespace(folder_path="", project_id="p", doc_id="d"),
        "other",
        lines,
    )
    assert [fact["reason"] for fact in facts] == [
        "aggregate_shorthand",
        "observed_distribution",
    ]
    assert facts[0]["line"] == 6 and facts[1]["line"] == 8 and facts[1]["end_line"] == 10
    tables = review.observed_distribution_tables(lines)
    assert tables == [dict(start_line=8, end_line=10)]
    notes = notices.collect(lines, [], [])
    assert {note["code"] for note in notes} == {"OBSERVED_DISTRIBUTION"}
    guidance = review.template_guidance(
        _indexed_lines("```sql\nSELECT * WHERE dt = {{start_date}}\nCASE WHEN 'day' = 'day'\n```")
    )
    assert "疑似动态参数行=[2]" in guidance
    assert "疑似 SQL 字面量分支行=[3]" in guidance
    assert any(
        note["code"] == "SQL_TEMPLATE"
        for note in notices.collect(
            _indexed_lines("```sql\nSELECT * WHERE dt = {{start_date}}\n```"), [], []
        )
    )
    for ambiguous in (
        "# Metric\n```sql\nSUM(a)\n```\nSUM(...)\n# Other\n```sql\nSUM(b)\n```",
        "# Metric\n```sql\nAVG(net_amt)\n```\nSUM(...)",
        "# Metric\nSUM(...)\n```sql\nSUM(net_amt)\n```",
    ):
        assert not review.formula_context(_indexed_lines(ambiguous))


def test_sql_literal_comparison_is_not_a_parameter_marker():
    from semantica_agent.modules.documents import notices, review

    assert review.sql_template_hints(_indexed_lines("```sql\nWHERE 'all' = 'active'\n```")) == {
        "parameter_lines": [],
        "literal_branch_lines": [],
        "block_lines": [],
    }
    assert review.sql_template_hints(_indexed_lines("```sql\nWHERE 'all' = 'all'\n```")) == {
        "parameter_lines": [],
        "literal_branch_lines": [2],
        "block_lines": [2],
    }
    variants = _indexed_lines(
        "```sql\nWHERE ('all' = 'all')\nCASE WHEN ('day' = 'day') THEN 1 END\n"
        "CASE 'all' = 'all'\n```\n\n```sql\nSELECT * WHERE dt >= <start_date>\n"
        "SELECT '<span>' || <time>\nSELECT '<br>'\n```"
    )
    hints = review.sql_template_hints(variants)
    assert hints == {
        "parameter_lines": [8, 9],
        "literal_branch_lines": [2, 3, 4],
        "block_lines": [2, 8],
    }
    guidance = review.template_guidance(variants)
    assert "疑似动态参数行=[8, 9]" in guidance
    assert "疑似 SQL 字面量分支行=[2, 3, 4]" in guidance
    sql_notes = [n for n in notices.collect(variants, [], []) if n["code"] == "SQL_TEMPLATE"]
    assert [n["start_line"] for n in sql_notes] == [2, 8]
    assert review.sql_template_hints(_indexed_lines("```sql\nSELECT '<br>'\n```")) == {
        "parameter_lines": [],
        "literal_branch_lines": [],
        "block_lines": [],
    }


@pytest.mark.parametrize(
    "pending",
    [
        {"reason": "简写缺少 operand", "proof": 1},
        {"reason": "aggregate_shorthand", "proof": 1, "detail": "extra"},
        {"reason": "aggregate_shorthand", "proof": 2},
    ],
)
def test_typed_reconciliation_rejects_non_exact_questions(pending):
    from semantica_agent.modules.documents import batches, references

    piece = batches.Piece(_indexed_lines("# Metric\nSUM(net_amt)\nSUM(...)"), [])
    facts = [
        dict(
            reason="aggregate_shorthand",
            proof=1,
            line=3,
            shorthand_line=3,
            expression_line=2,
            heading_line=1,
            function="SUM",
            field="net_amt",
            expression="SUM(net_amt)",
        )
    ]
    gen = dict(pending_verification_items=[pending])
    verified = dict(
        status="ok",
        verified_mentions=[{"normalized_term": "metric"}],
        confirmed_proofs=[1],
        verification_diffs=[],
        pending_verification_items=[],
    )
    result = references.reconcile(piece, gen, verified, facts)
    assert result["pending_verification_items"] == [pending]
    valid_gen = dict(pending_verification_items=[dict(reason="aggregate_shorthand", proof=1)])
    assert (
        references.reconcile(piece, valid_gen, verified, facts)["pending_verification_items"] == []
    )
    for bad_fact in (
        dict(reason="aggregate_shorthand", proof=1, line=3),
        dict(
            reason="aggregate_shorthand",
            line=3,
            shorthand_line=3,
            expression_line=2,
            heading_line=1,
        ),
        dict(
            reason="aggregate_shorthand",
            proof=1,
            line=3,
            shorthand_line=3,
            expression_line=999,
            heading_line=1,
            function="DROP TABLE",
            field="x y",
            expression="anything",
        ),
        dict(
            reason="aggregate_shorthand",
            proof=1,
            line=3,
            shorthand_line=3,
            expression_line=2,
            heading_line=1,
            function="SUM",
            field="other_amt",
            expression="SUM(other_amt)",
        ),
    ):
        assert (
            references.reconcile(piece, valid_gen, verified, [bad_fact])[
                "pending_verification_items"
            ]
            == valid_gen["pending_verification_items"]
        )
    reversed_piece = batches.Piece(_indexed_lines("# Metric\nSUM(...)\nSUM(net_amt)"), [])
    reversed_fact = [
        dict(
            reason="aggregate_shorthand",
            proof=1,
            line=2,
            shorthand_line=2,
            expression_line=3,
            heading_line=1,
            function="SUM",
            field="net_amt",
            expression="SUM(net_amt)",
        )
    ]
    assert (
        references.reconcile(reversed_piece, valid_gen, verified, reversed_fact)[
            "pending_verification_items"
        ]
        == valid_gen["pending_verification_items"]
    )
    window2 = batches.Piece(
        [dict(line_no=20, text="- 聚合: `SUM(...)`", section_id="s")],
        [dict(line_no=1, text="# Metric", section_id="s")],
    )
    cross_fact = [
        dict(
            reason="aggregate_shorthand",
            proof=1,
            line=20,
            shorthand_line=20,
            expression_line=5,
            heading_line=1,
            function="SUM",
            field="net_amt",
            expression="SUM(net_amt)",
        )
    ]
    assert (
        references.reconcile(window2, valid_gen, verified, cross_fact)["pending_verification_items"]
        == []
    )


def test_distribution_reconciliation_requires_the_whole_table_window():
    from semantica_agent.modules.documents import batches, references

    facts = [dict(reason="observed_distribution", proof=1, line=2, end_line=4)]
    gen = dict(pending_verification_items=[dict(reason="observed_distribution", proof=1)])
    verified = dict(
        status="ok",
        verified_mentions=[{"normalized_term": "distribution"}],
        confirmed_proofs=[1],
        verification_diffs=[],
        pending_verification_items=[],
    )
    partial = batches.Piece(_indexed_lines("title\n| status | frequency |\n|---|---|"), [])
    full = batches.Piece(_indexed_lines("title\n| status | frequency |\n|---|---|\n| ok | 4 |"), [])
    assert partial.payload(dict(reference_checks=facts))["reference_checks"] == []
    assert full.payload(dict(reference_checks=facts))["reference_checks"] == facts
    assert references.reconcile(partial, gen, verified, facts)["pending_verification_items"]
    assert references.reconcile(full, gen, verified, facts)["pending_verification_items"] == []


def test_typed_reconciliation_rejects_warning_or_unconfirmed_verifier():
    from semantica_agent.modules.documents import batches, references

    piece = batches.Piece(_indexed_lines("# Metric\nSUM(net_amt)\nSUM(...)"), [])
    facts = [
        dict(
            reason="aggregate_shorthand",
            proof=1,
            line=3,
            shorthand_line=3,
            expression_line=2,
            heading_line=1,
            function="SUM",
            field="net_amt",
            expression="SUM(net_amt)",
        )
    ]
    gen = dict(pending_verification_items=[dict(reason="aggregate_shorthand", proof=1)])
    base = dict(
        verified_mentions=[{"normalized_term": "metric"}],
        confirmed_proofs=[1],
        verification_diffs=[],
        pending_verification_items=[],
    )
    for verified in (dict(base, status="warning"), dict(base, status="ok", confirmed_proofs=[])):
        assert references.reconcile(piece, gen, verified, facts)["pending_verification_items"]


def test_navigation_preview_blocks_structured_and_normative_narrative_routes():
    from semantica_agent.modules.documents import notices

    for item, expected in (
        *(
            (dict(triage_category="SKIP_DISTILL", statement_type=kind), "PREVIEW_AS_DEFINITION")
            for kind in ("filter", "定义", " formula ", "process", "scenario")
        ),
        (dict(triage_category="SKIP_DISTILL", statement_type="formula"), "PREVIEW_AS_DEFINITION"),
        (
            dict(
                triage_category="SCENARIO_CONTEXT",
                mention_role="context",
                summary_claim="订单流程",
            ),
            "PREVIEW_AS_DEFINITION",
        ),
        (
            dict(
                triage_category="SKIP_DISTILL",
                statement_type="skip",
                mention_role="note",
                summary_claim="仅限会员",
            ),
            "RESTRICTED_STATEMENT",
        ),
    ):
        verification = {
            "verified_mentions": [dict(start_line=2, end_line=2, **item)],
            "verification_diffs": [],
        }
        notices.guard(verification, [{"code": "NAVIGATION_PREVIEW", "start_line": 2}])
        assert {row["code"] for row in verification["verification_diffs"]} == {expected}


@pytest.mark.parametrize(
    "spans,passes",
    [
        ([(2, 2), (3, 3), (6, 6)], True),
        ([(2, 6)], True),
        ([(2, 3), (3, 6)], True),
        ([(2, 2), (6, 6)], False),
        ([(1, 3), (6, 6)], False),
        ([(2, 3), (6, 7)], False),
        ([(1, 7)], False),
        ([(1, 1)], False),
        ([], False),
    ],
)
def test_multiline_candidate_requires_contained_mention_coverage(spans, passes):
    from semantica_agent.modules.documents.batches import combine

    left = window(1, ["intro"], "intro", "intro")
    right = window(
        2, ["intro", "alpha", "| a | b |", "|---|---|", "   ", "beta", "end"], "group_a", "claim"
    )
    _, generated, verified = right
    generated["candidates"][0].update(start_line=3, end_line=7)
    generated["mentions"] = [
        dict(
            generated["mentions"][0],
            normalized_term=f"metric_{start}",
            start_line=start + 1,
            end_line=end + 1,
        )
        for start, end in spans
    ]
    verified["verified_mentions"] = generated["mentions"].copy()
    issues = combine([left, right])[1]["verification_diffs"]
    if passes:
        assert not issues
    else:
        assert "MENTION_COVERAGE_MISMATCH" in {issue["code"] for issue in issues}


@pytest.mark.parametrize("change", ["term", "summary", "count"])
def test_exact_mention_identity_remains_required(change):
    from semantica_agent.modules.documents.batches import combine

    left = window(1, ["alpha"], "alpha", "alpha")
    right = window(2, ["beta", "gamma"], "beta", "beta")
    _, generated, verified = right
    if change == "term":
        generated["candidates"][0]["term"] = "other"
    else:
        generated["candidates"][0]["end_line"] = 3
        generated["mentions"][0]["end_line"] = 3
        mention = generated["mentions"][0]
        verified["verified_mentions"] = (
            [dict(mention, summary_claim="other")] if change == "summary" else [mention, mention]
        )
    assert "MENTION_COVERAGE_MISMATCH" in {
        d["code"] for d in combine([left, right])[1]["verification_diffs"]
    }


_DISTRIBUTION = ["| 筛选值 | 频次 |", "|---|---|", "| col_g NOT IN (1) | 3 |"]
_DIST_HEADING = "## 筛选值分布（多值组合 = 口径不固定，编排器需验证）"


@pytest.mark.parametrize(
    "heading", [_DIST_HEADING, "##筛选值分布(多值组合=口径不固定,编排器需验证)"]
)
def test_observed_boundary_ignores_raw_text_only(heading):
    from semantica_agent.modules.documents.batches import combine

    left = window(1, ["col_g"], "col_g", "alpha")
    right = window(2, [heading, "", *_DISTRIBUTION], "col_g", "beta", 4)
    assert not combine([left, right])[2]
    right[2]["boundary_status"] = "warning"
    assert [d["code"] for d in combine([left, right])[1]["verification_diffs"]] == [
        "BOUNDARY_UNCONFIRMED"
    ]
    right[2]["boundary_status"] = "ok"
    right[1]["candidates"][0]["summary"] = "col_g NOT IN (1)"
    assert {d["code"] for d in combine([left, right])[1]["verification_diffs"]} == {
        "CROSS_BATCH_EXCEPTION"
    }


@pytest.mark.parametrize(
    "rule", ["WHERE col_g NOT IN (1)", "所有规则不得排除 group_a", "但需核实", "## 例外"]
)
def test_observed_boundary_still_checks_adjacent_rules(rule):
    from semantica_agent.modules.documents.batches import combine

    left = window(1, ["alpha"], "alpha", "alpha")
    right = window(2, [_DIST_HEADING, *_DISTRIBUTION, "", rule], "beta", "beta", 5)
    assert {d["code"] for d in combine([left, right])[1]["verification_diffs"]} == {
        "CROSS_BATCH_EXCEPTION"
    }


def test_exploratory_filter_exemption_is_limited_to_raw_seam():
    from semantica_agent.modules.documents.batches import combine

    left = window(1, ["intro"], "alpha", "alpha")
    rows = ["| 条件 | 说明 |", "|---|---|", "| col_g NOT IN ('A') | 业务筛选(不固定) |"]
    middle = window(2, rows, "col_g", "sample", 2)
    right = window(5, ["beta"], "beta", "beta")
    assert not combine([left, middle, right])[2]
    shared = window(5, ["col_g"], "col_g", "sample")
    assert {d["code"] for d in combine([middle, shared])[1]["verification_diffs"]} == {
        "CROSS_BATCH_EXCEPTION"
    }
    unanchored = window(2, rows, "col_g", "sample")
    assert {d["code"] for d in combine([unanchored, right])[1]["verification_diffs"]} == {
        "CROSS_BATCH_EXCEPTION"
    }
    middle[0].lines[-1]["text"] = "| col_g NOT IN ('A') | 业务筛选(固定) |"
    assert {d["code"] for d in combine([middle, right])[1]["verification_diffs"]} == {
        "CROSS_BATCH_EXCEPTION"
    }


@pytest.mark.parametrize(
    "cells,target,expected",
    [
        ("`SUM(col_a…`", "```sql\nSUM(col_a)\n```", {"extension_line": 2}),
        ("SUM(col_a...", "SUM(col_a) + SUM(col_a)", {}),
        (
            "SUM(col_a...",
            "| 条件 | 说明 |\n|---|---|\n"
            "| col_a = 'V1' | 业务筛选(不固定) |\n"
            "| col_a = 'V2' | 业务筛选(不固定) |",
            {},
        ),
        ("`col_a` = 1; SUM(col_a…", "`col_a` = 1\nSUM(col_a)", {}),
        ("abc1; 12345678…", "abc1\n123456789", {}),
        ("x" * 257 + "; SUM(col_a…", "x" * 257 + "\nSUM(col_a)", {}),
        (
            "SUM(col_a... | CASE WHEN col_g…",
            "| CASE WHEN col_g = 1 |\nSUM(col_a)",
            {},
        ),
        (
            "SUM(col_a... | col_b = 'V1'...",
            "SUM(col_a)\n| 条件 | 说明 |\n|---|---|\n"
            "| col_b = 'V1' AND col_g = 1 | 业务筛选(不固定) |",
            {"extension_lines": [1, 4]},
        ),
        (
            "CASE WHEN col_g IN ('G1', 'G2...",
            "| 条件 | 说明 |\n|---|---|\n"
            "| CASE WHEN col_g IN ('G1', 'G2') THEN 'W' ELSE 'E' END = 'E' | 业务筛选(不固定) |\n"
            "| CASE WHEN col_g IN ('G1', 'G2') THEN 'W' ELSE 'E' END = 'W' | 业务筛选(不固定) |",
            {"extension_lines": [3, 4]},
        ),
        (
            "col_a = 'V1'; col_a = 'V2...",
            "| 条件 | 说明 |\n|---|---|\n"
            "| col_a = 'V1' | 业务筛选(不固定) |\n"
            "| col_a = 'V2-A' | 业务筛选(不固定) |\n"
            "| col_a = 'V2-B' | 业务筛选(不固定) |",
            {"extension_lines": [3, 4, 5]},
        ),
        (
            "SUM(col_a... | SUM(col_b…",
            "SUM(col_a) + SUM(col_b)",
            {"extension_line": 1},
        ),
        (
            "col_a = 'V1'; col_a = 'V2'...",
            "| `col_a = 'V1'` |\n| col_a = 'V2' AND col_g |",
            {},
        ),
        (
            "col_a = 'A;B'; col_g IN…",
            "| 条件 | 说明 |\n|---|---|\n"
            "| col_a = 'A;B' | 业务筛选(不固定) |\n"
            "| col_g IN (1) | 业务筛选(不固定) |",
            {"extension_lines": [3, 4]},
        ),
        ("col_a = 'A;B'; col_g IN…", "col_a = 'A;B'\ncol_g IN (1)", {}),
        ('col_a = "A;B"…', 'col_a = "A;B" AND col_g', {"extension_line": 1}),
        ("col_a = `A;B`…", "col_a = `A;B` AND col_g", {"extension_line": 1}),
        ("SUM(col_a...", r"| SUM(col_a\|x |", {"extension_line": 1}),
        ("SUM(col_a...", r"| SUM(col_a | next |", {}),
        ("SUM(col_a...", "| `SUM(col_a` | next |", {}),
        ("SUM(col_a...", "| `SUM(col_a)...` |", {}),
        ("SUM(col_a...", "SUM(col_a…echo", {}),
        ("SUM(col_a)", "SUM(col_a)", {}),
        ("col_g NOT...", "\n".join(_DISTRIBUTION), {}),
        ("col_g NOT IN (1); SUM(col_a…", "\n".join([*_DISTRIBUTION, "SUM(col_a)"]), {}),
        ("abc; SUM(col_a…", "abc\nSUM(col_a)", {}),
        ("col_a = 1; SUM(col_a…", "| col_a = 1... |\nSUM(col_a)", {}),
        ("col_a = 1; SUM(col_a…", "col_a = 10\nSUM(col_a)", {}),
        ("col_a = 1; SUM(col_a…", "col_a = 1\nSUM(col_a", {}),
        ("SUM(col_a... | short…", "SUM(col_a)\nshorter", {}),
        ("SUM(col_a... | SUM(col_b…", "SUM(col_a)\nSUM(col_b...", {}),
        ("SUM(col_a... | " + "x" * 257 + "…", "SUM(col_a)\n" + "x" * 258, {}),
    ],
)
def test_literal_preview_extensions(cells, target, expected):
    from semantica_agent.modules.documents.references import _extension

    assert _extension(f"| [detail](detail.md) | {cells} |", target) == expected


@pytest.mark.parametrize("quote", ['"', "`"])
def test_unbalanced_preview_invalidates_other_resolved_cells(quote):
    from semantica_agent.modules.documents.references import _extension

    fragment = f"col_a = 'V1'; col_a = {quote}V2"
    assert (
        _extension(
            f"| [detail](detail.md) | SUM(col_a… | {fragment}... |",
            f"SUM(col_a)\n{fragment}{quote}",
        )
        == {}
    )
    assert (
        _extension(
            "| [detail](detail.md) | SUM(col_a… | col_a = 'V1'; col_a = 'V2... |",
            "SUM(col_a)\ncol_a = 'V1'\ncol_a = 'V2_NO_CLOSE",
        )
        == {}
    )
    for preview_frag, target_expr in (
        ("col_a = 'V2...", "col_a = 'V2abc''"),
        ("col_a = 'V2...", r"col_a = 'V2abc\'"),
        ("col_a = 'V2...", "col_a = 'V2a' AND col_b = 'open"),
        (r"col_a = 'abc\...", r"col_a = 'abc\'"),
        ("col_a = 'abc'...", "col_a = 'abc''def"),
        ("col_a = 'abc'...", "col_a = 'abc''def'"),
        ("col_a = 'abc ...", "col_a = 'abcdef'"),
        ("col_a = 'V2...", "'unclosed col_a = 'V2-A'"),
        ("SUM(col_a...", r"msg = 'abc\SUM(col_a)'"),
    ):
        assert (
            _extension(
                f"| [detail](detail.md) | {preview_frag} |",
                f"| 条件 | 说明 |\n|---|---|\n| {target_expr} | 业务筛选(不固定) |",
            )
            == {}
        )
    assert _extension("| [detail](detail.md) | aaaaaaaa... |", "aaaaaaaaaX") == {}


def test_distribution_shaped_table_with_normative_row_still_flags_boundary():
    from semantica_agent.modules.documents.batches import combine

    left = window(1, ["alpha"], "alpha", "alpha")
    normative_table = ["| 条件 | 频次 |", "|---|---|", "| 所有订单不得计入退款 | 3 |"]
    right = window(2, normative_table, "beta", "beta", 2)
    assert {d["code"] for d in combine([left, right])[1]["verification_diffs"]} == {
        "CROSS_BATCH_EXCEPTION"
    }


def test_multi_piece_single_line_candidate_requires_exact_term_and_span():
    from semantica_agent.modules.documents.batches import combine

    left = window(1, ["alpha"], "alpha", "alpha")
    right = window(2, ["beta", "gamma"], "beta", "beta")
    right[1]["candidates"].append(
        dict(
            term="gamma",
            summary="gamma",
            section_id=right[1]["candidates"][0]["section_id"],
            start_line=3,
            end_line=3,
        )
    )
    assert {d["code"] for d in combine([left, right])[1]["verification_diffs"]} == {
        "MENTION_COVERAGE_MISMATCH"
    }


@pytest.mark.parametrize(
    "link",
    ["detail", "[a](a.md) [b](b.md)", "[a](https://example.org/a.md)", "[a](//example.org/a.md)"],
)
def test_preview_requires_one_local_link(link):
    from semantica_agent.modules.documents.references import _extension

    assert _extension(f"| {link} | SUM(col_a… |", "SUM(col_a)") == {}


@pytest.mark.parametrize(
    "location,expected,display",
    [
        ({"extension_line": 3}, {"extension_line": 3}, "3"),
        ({"extension_lines": [3]}, {"extension_line": 3}, "3"),
        ({"extension_lines": [2, 5]}, {"extension_lines": [2, 5]}, "2, 5"),
    ],
)
def test_clean_navigation_locations(location, expected, display):
    from semantica_agent.modules.documents import notices

    row = "| [detail](detail.md) | CASE WHEN col_g... |"
    lines = _indexed_lines(f"## 导航\n| 变体 | 表达式 |\n|---|---|\n{row}")
    fact = dict(reason="link_exists", line=4, path="detail.md", **location)
    notes = notices.collect(lines, [fact], [])
    assert notes == [
        dict(
            code="NAVIGATION_PREVIEW",
            start_line=4,
            end_line=4,
            target_path="detail.md",
            message=(
                f"已定位详情文档 detail.md第 {display} 行。本行仅供选择口径，不能直接用于计算。"
            ),
            **expected,
        )
    ]
    mention = dict(
        start_line=4,
        end_line=4,
        summary_claim=row,
        triage_category="SKIP_DISTILL",
        mention_role="note",
        statement_type="skip",
    )
    verification = dict(
        verified_mentions=[mention], verification_diffs=[], pending_verification_items=[]
    )
    notices.guard(verification, notes, lines)
    assert verification["verification_diffs"] == verification["pending_verification_items"] == []


@pytest.mark.parametrize(
    "location",
    [
        {},
        {"extension_line": True},
        {"extension_line": 0},
        {"extension_line": "2"},
        *(
            {"extension_lines": value}
            for value in ([], [0], [-1], [True], [2, 2], [3, 1], [1, "2"], (1, 2), None)
        ),
    ],
)
def test_truncated_navigation_requires_valid_locations(location):
    from semantica_agent.modules.documents import notices

    lines = _indexed_lines("## 导航\n| [detail](detail.md) | SUM(col_a… |")
    fact = dict(reason="link_exists", line=2, path="detail.md", **location)
    assert notices.collect(lines, [fact], []) == []


def _wave5_plan_args(rows, title="样本", digest="sha5", window=65536, limit=None):
    from types import SimpleNamespace

    from semantica_agent.request_budget import ModelBudget

    budget = ModelBudget(window=window, output=1024, margin=512)
    settings = SimpleNamespace(
        platform_model_budgets=dict.fromkeys(("g", "v"), budget),
        zone_a_model_budgets={},
        zone_a_navigation_context=True,
        zone_a_max_batch_bytes=limit,
        zone_a_disable_thinking_models=(),
    )
    lines = [dict(line_no=n, section_id="s1", text=text) for n, text in enumerate(rows, 1)]
    return (
        settings,
        ("g", "v"),
        {},
        lines,
        [dict(title=title, start_line=1, level=1)],
        "v1",
        digest,
        "http://local",
    )


@pytest.mark.parametrize(
    "args,digests",
    [
        (
            (
                [
                    "# 口径变体：样本额(暂)",
                    "- variant_id: `001`",
                    "| 条件 | 类型 |",
                    "|---|---|",
                    "| x IN (1,2,3,4) | 业务筛选(不固定) |",
                ],
            ),
            (
                "b98099985af29553ae7969e3a6d1271f4da74ecf3ff7d737532cb45212a93476",
                "e137cb0c12fbfb549fb0c7ee0412ce43421dedcee13f4f08dbd9e7a850581a69",
                "c95bf366ce9d06f744ee2d8965ca6600c359e045a608a590de48c2bb2ee256ea",
            ),
        ),
        (
            (["先汇总再相除"], "口径", "sha1"),
            (
                "315a7c2ad49e38fa446a914113e6cf3ac0601c48e70f950048cb1b7c5e931b8d",
                "db5e3d2a999cd4e9498a55b9e1d19d1a043962fb3689f9055dfbf21fb979f6a8",
                "672d46ad9a0e10a5c27b8fbb9d9a4de91603d874908230e238c00b6de0f4132f",
            ),
        ),
    ],
)
def test_wave5_frozen_profiles(args, digests):
    from semantica_agent.modules.documents import batches

    params = _wave5_plan_args(*args)
    assert batches.migration_plan(*params, None, False)[1][2] == digests[-1]
    for policy, digest in zip(("wave3", "wave4", "wave5"), digests, strict=True):
        models, (source, pieces, actual), _ = batches.migration_plan(*params, digest, False)
        assert actual == digest and models[0].policy == policy and len(pieces) == 1
        assert batches.migration_plan(*params, digest, True)[1] == (source, pieces, digest)
        for model, phase in zip(models, ("generate", "verify"), strict=True):
            request = batches.serialize_request(
                phase, model.name, model.budget, **pieces[0].payload(source)
            )
            model.budget.check(request)
            assert b"_wave" not in request


@pytest.mark.parametrize("window", [8000, 16384, 65536])
def test_wave5_piece_local_guidance_and_identity(window):
    import json
    from dataclasses import replace

    from semantica_agent.modules.documents import batches

    args = _wave5_plan_args(
        [
            "| 项目 | 口径 |",
            "|---|---|",
            "| 数据表 | grp_x.tbl_sample |",
            "普通说明",
            "| 错误做法 | 正确做法 |",
            "|---|---|",
            "| 取平均 | 先汇总金额，再计算占比 |",
        ],
        window=window,
        limit=124,
    )
    models, (source, pieces, digest), _ = batches.migration_plan(*args, None, False)
    assert len(pieces) > 1
    assert batches.migration_plan(*args, digest, False)[1][2] == digest
    for piece in pieces:
        numbers = {r["line_no"] for r in piece.lines}
        assert piece.anchor()["start_offset"] is None
        for model, phase in zip(models, ("generate", "verify"), strict=True):
            payload = piece.payload(source)
            if phase == "verify":
                payload["generated_payload"] = batches.EMPTY
            request = batches.serialize_request(phase, model.name, model.budget, **payload)
            model.budget.check(request)
            prompt = json.loads(request)["messages"][0]["content"]
            assert ("物理来源行=[3]" in prompt) == (3 in numbers)
            assert ("反模式/错正对照表行=[7]" in prompt) == (7 in numbers)
    changed = [replace(p, guidance="") for p in pieces]
    assert batches.plan_digest(source, *args[5:], models, changed) != digest


@pytest.mark.parametrize("policy", ["wave3", "wave4", "wave5"])
def test_wave5_renewal_keeps_matched_generate_bytes(policy):
    from semantica_agent.modules.documents import batches

    args = _wave5_plan_args(["先汇总再相除"])
    models, (source, pieces, _), _ = batches._migration_plan(
        *args, None, False, guidance_policy=policy
    )
    original = dict(source, anchor_rule=batches.COMPACT_RULE)
    digest = batches.plan_digest(original, *args[5:], models, pieces)
    renewed, (updated, windows, revised), _ = batches.migration_plan(*args, digest, True)
    assert renewed[0].policy == policy and windows == pieces and revised != digest
    assert updated["anchor_rule"] == batches.VERIFY_RULE
    for phase in ("generate", "verify"):
        before = batches.serialize_request(
            phase, "g", models[0].budget, **pieces[0].payload(original)
        )
        after = batches.serialize_request(
            phase, "g", renewed[0].budget, **windows[0].payload(updated)
        )
        assert (before == after) == (phase == "generate")
    with pytest.raises(batches.DualModelCallError) as changed:
        batches.migration_plan(*args[:-1], "http://other", digest, True)
    assert changed.value.code == "BATCH_PLAN_CHANGED"


def test_wave5_replays_notice_data_without_link_changes():
    from semantica_agent.modules.documents import batches, notices

    args = _wave5_plan_args(
        [
            "---",
            "status: draft",
            "---",
            "先汇总再相除",
            "| 项目 | 口径 |",
            "|---|---|",
            "| 物理字段 | `col_a` |",
        ]
    )
    facts = [
        dict(line=7, reason="column_exists", proof=1, column="col_a", table="grp_x.tbl_sample")
    ]
    old = notices.collect(args[3], facts, [], policy="wave4")
    live = notices.collect(args[3], facts, [])
    args[2].update(reference_checks=facts, review_notices=live, _wave4_notices=old)
    assert old != live
    for digest in (
        "f6a140402d7d2d92c22f60512e0354b714cdc5e895ff74a7d5a33e60d9d907b9",
        "dba027eec3988994f14dae81e091c571aafa91f8b5be94e7384d760044e5f977",
    ):
        _, (source, _, actual), _ = batches.migration_plan(*args, digest, False)
        assert (
            actual == digest and source["review_notices"] == old and "_wave4_notices" not in source
        )
    for window in (16384, 65536):
        budget = args[0].platform_model_budgets["g"].model_copy(update={"window": window})
        args[0].platform_model_budgets = dict.fromkeys(("g", "v"), budget)
        _, (source, pieces, _), _ = batches.migration_plan(*args, None, False)
        assert source["review_notices"] == live and all(
            p.anchor()["start_offset"] is None for p in pieces
        )


@pytest.mark.parametrize("prefix", ["不", "不能", "不得", "禁止"])
def test_wave5_piece_guidance_routes_average_prohibitions(prefix):
    from semantica_agent.modules.documents import review

    lines = _indexed_lines(f"{prefix}直接平均各订单占比\n先计算后展示\n直接平均订单级占比")
    hints = review.render_template_guidance(
        review.build_template_index(lines), whole_line_numbers={1, 2, 3}
    )
    assert "计算禁令或免除行=[1]" in hints
    assert "计算口径行=[2]" in hints


def test_wave5_notice_reconciliation_preserves_receipts_and_findings():
    from semantica_agent.modules.documents import batches, notices

    lines = _indexed_lines("---\nstatus: draft\n---")
    piece = batches.Piece(lines, [])
    notes = notices.collect(lines, [], [])
    assert notes != notices.collect(lines, [], [], policy="wave4")
    pending = dict(reason=notes[0]["message"], start_line=2, end_line=2)
    gen = dict(batches.EMPTY, pending_verification_items=[pending])
    verify = dict(
        status="ok", verified_mentions=[], verification_diffs=[], pending_verification_items=[]
    )

    def combine(item=pending, status="ok"):
        return batches.combine(
            [(piece, dict(gen, pending_verification_items=[item]), dict(verify, status=status))],
            review_notices=notes,
        )

    assert combine()[1]["verification_diffs"] == [] and not combine()[2]
    assert gen["pending_verification_items"] == [pending]
    _, warning, batches_with_warnings = combine(status="warning")
    assert batches_with_warnings == {1} and warning["status"] == "warning"
    assert [d["code"] for d in warning["verification_diffs"]] == ["BATCH_WARNING"]
    assert not combine(pending | dict(section_id="s"))[2]
    for change in (
        dict(section_id="other"),
        dict(end_line=3),
        dict(code="MODEL_REVIEW"),
        dict(reason=pending["reason"] + "缺少映射"),
        dict(detail="另有问题"),
    ):
        assert combine(pending | change)[2]


@pytest.mark.parametrize("policy", ["wave5", "current"])
@pytest.mark.parametrize("foreign", [True, False])
def test_wave5_notice_location_survives_final_audit(policy, foreign):
    from semantica_agent.modules.documents import batches, notices
    from semantica_agent.modules.documents.migrator import audit_dual_model_outputs

    left = window(1, ["样本甲"], "样本甲", "样本甲")
    right = window(2, ["样本乙"], "样本乙", "样本乙")
    note = dict(code="SCHEMA", start_line=1, end_line=1, message="格式提示")
    left[2]["verification_diffs"] = [dict(note, section_id="s")]
    target = right if foreign else left
    diff = dict(note, section_id="s" if foreign else "other")
    target[2]["verification_diffs"].append(diff)
    target[2]["status"] = "warning"
    gen, verified, warnings = batches.combine([left, right], review_notices=[note], policy=policy)
    assert warnings == ({2} if foreign else {1})
    lines = left[0].lines + right[0].lines
    notices.guard(verified, [note], lines=lines)
    result = audit_dual_model_outputs(
        project_id="p",
        project_type="warehouse",
        doc_id="d",
        version_id="v",
        content_sha256="a" * 64,
        parser_version="v2",
        normalized_text="样本甲\n样本乙",
        lines=lines,
        sections=[dict(section_id="s")],
        parser_warnings=[],
        generated_payload=gen,
        verification_payload=verified,
        review_notices=[note],
        policy=policy,
    )
    assert result["final_status"] == "verify_warning"
    assert verified["status"] == "warning"
    assert result["verification_diffs"][0] == diff
    assert [d["code"] for d in result["verification_diffs"]] == ["SCHEMA", "BATCH_WARNING"]


def test_wave3_frozen_plan_replays_bit_exact_through_migration_plan():
    from types import SimpleNamespace

    from semantica_agent.modules.documents import batches, notices
    from semantica_agent.request_budget import ModelBudget

    budget = ModelBudget(window=65536, output=1024, margin=512)
    settings = SimpleNamespace(
        platform_model_budgets={"g": budget, "v": budget},
        zone_a_model_budgets={},
        zone_a_navigation_context=True,
        zone_a_max_batch_bytes=None,
        zone_a_disable_thinking_models=(),
    )
    l_calc = [{"line_no": 1, "section_id": "s1", "text": "先汇总再相除"}]
    s_calc = [{"title": "口径", "start_line": 1, "level": 1}]
    l_filter = [
        {"line_no": 1, "section_id": "s1", "text": "| 条件 | 类型 |"},
        {"line_no": 2, "section_id": "s1", "text": "|---|---|"},
        {"line_no": 3, "section_id": "s1", "text": "| x = 'A' | 业务筛选(不固定) |"},
    ]
    s_filter = [{"title": "筛选", "start_line": 1, "level": 1}]
    l_nav = [
        {"line_no": 1, "section_id": "s1", "text": "## 导航"},
        {"line_no": 2, "section_id": "s1", "text": "| 变体 | 表达式 | WHERE |"},
        {"line_no": 3, "section_id": "s1", "text": "|---|---|---|"},
        {
            "line_no": 4,
            "section_id": "s1",
            "text": "| [detail](detail.md) | SUM(col_a... | col_b = 'V1'... |",
        },
    ]
    s_nav = [{"title": "导航", "start_line": 1, "level": 1}]
    w3_facts = [
        {"proof": 1, "reason": "link_exists", "line": 4, "path": "detail.md", "version": "v1"}
    ]
    w3_notes = notices.collect(l_nav, w3_facts, [])
    w4_facts = [
        {
            "proof": 1,
            "reason": "link_exists",
            "line": 4,
            "path": "detail.md",
            "version": "v1",
            "extension_lines": [1, 4],
        }
    ]
    w4_notes = notices.collect(l_nav, w4_facts, [])
    excerpt = [
        {
            "line": 4,
            "version": "v1",
            "start_line": 1,
            "end_line": 2,
            "text": "## 详情\nSUM(col_a)",
        }
    ]
    nav_source = {
        "reference_checks": w4_facts,
        "review_notices": w4_notes,
        "linked_excerpts": [],
        "_wave3_replay": {
            "reference_checks": w3_facts,
            "review_notices": w3_notes,
            "linked_excerpts": excerpt,
        },
    }
    cases = [
        (
            {},
            l_calc,
            s_calc,
            "sha1",
            "315a7c2ad49e38fa446a914113e6cf3ac0601c48e70f950048cb1b7c5e931b8d",
        ),
        (
            {},
            l_filter,
            s_filter,
            "sha2",
            "a718f695129ce826c1d645b2dcd532a5f38dea56a3c93801681824374dc153bc",
        ),
        (
            nav_source,
            l_nav,
            s_nav,
            "sha3",
            "4dbedb49fa01b7c2545a490224de343e4ab95ab9afc31d5dea81648d60ebbb1c",
        ),
        (
            {},
            [{"line_no": 1, "section_id": "s1", "text": "# 指标：特殊金额（暂）"}],
            [{"title": "特殊金额", "start_line": 1, "level": 1}],
            "special_tmp",
            "6a99d5da0361e2a5174aa56550e7e3533f0d6483d92dea8a8e879fcf7118d651",
        ),
        (
            {},
            [{"line_no": 1, "section_id": "s1", "text": "# 指标：特殊处理量"}],
            [{"title": "特殊处理量", "start_line": 1, "level": 1}],
            "special_proc",
            "c410b1279106b9f23a682143fd1dac632312c730e8f70072c81f47f9b577bfa1",
        ),
        (
            {},
            [
                {"line_no": 1, "section_id": "s1", "text": "| 条件 | 类型 |"},
                {"line_no": 2, "section_id": "s1", "text": "|---|---|"},
                {
                    "line_no": 3,
                    "section_id": "s1",
                    "text": "| CASE WHEN x IN (1,2,3,4) THEN 1 ELSE 0 END | 业务筛选(不固定) |",
                },
            ],
            [{"title": "筛选", "start_line": 1, "level": 1}],
            "root_case",
            "722704580eab922fc6a13906344228eee05b43507f5411fa8cf37ede57f6bb6a",
        ),
        (
            {},
            [
                {"line_no": 1, "section_id": "s1", "text": "| 条件 | 类型 |"},
                {"line_no": 2, "section_id": "s1", "text": "|---|---|"},
                {
                    "line_no": 3,
                    "section_id": "s1",
                    "text": "| col_b = 'V1' AND col_g = 1 | 业务筛选(不固定) |",
                },
            ],
            [{"title": "筛选", "start_line": 1, "level": 1}],
            "compound_and",
            "0d239de5f852bb2efdc1a834a815460b26a4bdd89c217a125f83f93f38f0f710",
        ),
        (
            {},
            [
                {"line_no": 1, "section_id": "s1", "text": "| 条件 | 类型 |"},
                {"line_no": 2, "section_id": "s1", "text": "|---|---|"},
                {
                    "line_no": 3,
                    "section_id": "s1",
                    "text": "| x = 1 # comment | 业务筛选(不固定) |",
                },
            ],
            [{"title": "筛选", "start_line": 1, "level": 1}],
            "hash_comment",
            "20043a6ed406a6353090ad0ad586da101055dd90ff22dd221be7b7e63740ab2c",
        ),
        (
            {},
            [
                {"line_no": 1, "section_id": "s1", "text": "| 条件 | 类型 |"},
                {"line_no": 2, "section_id": "s1", "text": "|---|---|"},
                {
                    "line_no": 3,
                    "section_id": "s1",
                    "text": "| x = 1 FOR SHARE | 业务筛选(不固定) |",
                },
            ],
            [{"title": "筛选", "start_line": 1, "level": 1}],
            "for_share",
            "a025a9c47b4fc534b09dbbadc3eed3ec066a319c2fb789a77ed17b63364c0218",
        ),
    ]
    for src, lines, sections, sha, wave3_digest in cases:
        _, (live_src, _, live), _ = batches.migration_plan(
            settings, ("g", "v"), src, lines, sections, "v1", sha, "http://local", None, False
        )
        assert live != wave3_digest
        _, (replayed_src, _, replayed), _ = batches.migration_plan(
            settings,
            ("g", "v"),
            src,
            lines,
            sections,
            "v1",
            sha,
            "http://local",
            wave3_digest,
            False,
        )
        assert replayed == wave3_digest
        if sha == "sha3":
            assert not live_src.get("linked_excerpts")
            assert replayed_src.get("linked_excerpts") == excerpt
        with pytest.raises(batches.DualModelCallError) as changed:
            batches.migration_plan(
                settings,
                ("g", "v"),
                src,
                lines,
                sections,
                "v1",
                sha,
                "http://local",
                "0" * 64,
                False,
            )
        assert changed.value.code == "BATCH_PLAN_CHANGED"


def test_excerpts_reuse_prefetched_bodies_without_extra_queries():
    from semantica_agent.modules.documents import notices

    class _NoQuerySession:
        calls = 0

        def scalar(self, *_args, **_kwargs):
            self.calls += 1
            raise AssertionError("should reuse prefetched body")

    lines = _indexed_lines("规则详见[详情](detail.md)中的指标汇总")
    facts = [dict(reason="link_exists", line=1, path="detail.md", version="v1")]
    bodies = {"v1": "## 指标汇总\n内容行一\n内容行二"}
    session = _NoQuerySession()
    result = notices.excerpts(session, "proj_1", lines, facts, [], bodies=bodies)
    assert session.calls == 0
    assert len(result) == 1 and "内容行一" in result[0]["text"]


def test_extension_requires_text_inputs():
    from semantica_agent.modules.documents.references import _extension

    assert _extension(None, "SUM(col_a)") == {}
    assert _extension("| [detail](detail.md) | SUM(col_a… |", None) == {}


def test_distribution_cells_preserve_escaped_pipes_and_match_code_delimiters():
    from semantica_agent.modules.documents.statements import _table_cells

    assert _table_cells(r"| ``a|`b`` | 5 | label\|") == ["``a|`b``", "5", r"label\|"]


def test_distribution_detector_ignores_rules_and_fenced_tables():
    from semantica_agent.modules.documents import review

    for non_dist in (
        "| status | rule |\n|---|---|\n| active | required |",
        "| status | frequency rule |\n|---|---|\n| active | at least 3 records |",
        "| status | count rule |\n|---|---|\n| active | 3 |",
        "| status | distribution rule |\n|---|---|\n| active | 40% |",
        "| status | frequency |\n|---|---|\n| active | at least 3 records |",
        "```\n| status | frequency |\n|---|---|\n| active | 3 |\n```",
        "| status | frequency |\n|---|---|\n| active | 3 |\n| broken | 4 | extra |",
    ):
        assert review.observed_distribution_tables(_indexed_lines(non_dist)) == []
    escaped = _indexed_lines("| filter | frequency |\n|---|---|\n| `a|b` or 3 \\| 4 | 12.5% |")
    assert review.observed_distribution_tables(escaped) == [dict(start_line=1, end_line=3)]


def test_small_window_live_prompts_include_route_guard_without_mutating_frozen_replay():
    from types import SimpleNamespace

    from semantica_agent.modules.documents import batches, migrator
    from semantica_agent.modules.documents.statements import ROUTE_CONTRACT
    from semantica_agent.request_budget import ModelBudget

    small = ModelBudget(window=8000, output=1024, margin=512)
    large = ModelBudget(window=16000, output=1024, margin=512)
    live_small = migrator.migration_prompts(small, False)
    live_large = migrator.migration_prompts(large, False)
    prior_small = migrator.migration_prompts(small, "prior")
    legacy_small = migrator.migration_prompts(small, True)

    guard_tokens = (
        "Never pair process/scenario/reference",
        "only for pure flow, scenario-metric membership, or approved Zone C topic references",
        "anchor bullet constraints per line",
        "Only literal ellipsis shorthand like SUM(...) without a column/expression operand is "
        "definition/primary_def/DEFINITIONAL; a full aggregate like SUM(amount) is "
        "formula/formula/DEFINITIONAL.",
        "Extract rows of alias/expression mapping tables",
    )
    verify_token = "Preserve accurate generated mentions verbatim"
    assert live_large == migrator.PROMPTS
    assert legacy_small == migrator.LEGACY_PROMPTS
    assert live_small != prior_small
    for phase in ("generate", "verify"):
        for token in guard_tokens:
            assert token in live_small[phase]
            assert token in live_large[phase]
            assert token not in prior_small[phase]
            assert token not in legacy_small[phase]
        assert (verify_token in live_small[phase]) is (phase == "verify")
        assert (verify_token in live_large[phase]) is (phase == "verify")
        assert verify_token not in prior_small[phase]
        assert verify_token not in legacy_small[phase]
        assert ROUTE_CONTRACT not in live_small[phase]
        assert ROUTE_CONTRACT in live_large[phase]

    names = ("g", "v")
    lines = [dict(line_no=1, text="维护要求：规则变化时应同步更新。", section_id="s")]
    sections = [dict(title="维护要求", start_line=1, level=1)]
    for budgets in ((small, small), (small, large), (large, small), (large, large)):
        settings = SimpleNamespace(
            platform_model_budgets=dict(zip(names, budgets, strict=True)),
            zone_a_model_budgets={},
            zone_a_navigation_context=False,
            zone_a_max_batch_bytes=None,
            zone_a_disable_thinking_models=(),
        )
        _, planned, _ = batches.migration_plan(
            settings, names, {}, lines, sections, "v", "sha", "url", None, False
        )
        guided = budgets == (large, large)
        assert ("review_guidance" in planned[0]) is guided
        for phase, model, budget in zip(("generate", "verify"), names, budgets, strict=True):
            payload = batches.serialize_request(phase, model, budget, **planned[0]).decode()
            for token in guard_tokens:
                assert token in payload
            assert (verify_token in payload) is (phase == "verify")
            assert (ROUTE_CONTRACT in payload) is (budget is large)
            if guided:
                assert "formula/formula/DEFINITIONAL" in payload
                assert "业务常见说法或同义表达映射表" in payload
                assert ("逐字保持 normalized_term" in payload) is (phase == "verify")
            budget.check(payload.encode())


def test_bounded_verify_policy_fits_large_doc_in_single_batch_and_replays_historical_digest():
    from semantica_agent.modules.documents import batches, migrator
    from semantica_agent.request_budget import ModelBudget

    gen = batches.Model("gen-large", ModelBudget(window=1_000_000, output=393_216, margin=8_192))
    ver = batches.Model("ver-large", ModelBudget(window=262_144, output=131_072, margin=8_192))
    lines = [{"line_no": 1, "text": "# 口径变体：测试指标", "section_id": "sec_1"}]
    for idx in range(2, 92):
        lines.append(
            {
                "line_no": idx,
                "text": f"| col_pair IN ({', '.join(f"'AA-{n:03d}'" for n in range(55))}) | 筛选 |",
                "section_id": "sec_1",
            }
        )
    sections = [{"title": "口径变体：测试指标", "start_line": 1, "level": 1}]
    base_source = {"project_id": "p", "doc_id": "d", "version_id": "v", "title": "测试"}

    legacy_source = dict(base_source, anchor_rule=migrator.VERIFY_RULE)
    legacy_pieces = batches.plan(legacy_source, lines, sections, gen, ver)
    legacy_digest = batches.plan_digest(
        legacy_source, "zone_a_parser_v2", "sha", "http://llm", [gen, ver], legacy_pieces
    )
    assert len(legacy_pieces) > 1

    new_source, new_pieces, new_digest = batches.plan_for_task(
        base_source, lines, sections, "zone_a_parser_v2", "sha", "http://llm", [gen, ver], None
    )
    assert new_source["preflight_policy"] == batches.PREFLIGHT_BOUNDED_VERIFY
    assert len(new_pieces) == 1
    assert new_digest != legacy_digest

    replayed_legacy = batches.plan_for_task(
        base_source,
        lines,
        sections,
        "zone_a_parser_v2",
        "sha",
        "http://llm",
        [gen, ver],
        legacy_digest,
    )
    assert replayed_legacy[2] == legacy_digest
    assert len(replayed_legacy[1]) == len(legacy_pieces)

    replayed_new = batches.plan_for_task(
        base_source,
        lines,
        sections,
        "zone_a_parser_v2",
        "sha",
        "http://llm",
        [gen, ver],
        new_digest,
    )
    assert replayed_new[2] == new_digest
    assert len(replayed_new[1]) == 1
