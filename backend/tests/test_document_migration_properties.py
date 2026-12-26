"""Properties of migration envelopes, partial receipts, evidence and boundaries."""

import json
from hashlib import sha256
from io import BytesIO
from itertools import product

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from test_document_batches import Batches, window
from test_document_snapshots import ZONE, stage
from test_document_snapshots import kb as kb
from test_stage1_semantic_v2 import env as env
from test_stage1_semantic_v2 import run

from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.documents import batches, notices, references, review
from semantica_agent.modules.documents.checkpoints import Checkpoints
from semantica_agent.modules.documents.migrator import (
    DualModelCallError,
    HttpPlatformDualModelClient,
    audit_dual_model_outputs,
)
from semantica_agent.modules.documents.models import (
    ZoneAMigrationBatch,
    ZoneAMigrationCall,
    ZoneAMigrationTask,
)
from semantica_agent.request_budget import ModelBudget


def test_replay_keeps_generation_bytes_and_updates_only_the_selected_model():
    # 53522d5 c1507ee 74e1ddc f9ca3b7 5547303. Exercise both prompt tiers.
    for size, outputs, disabled in product(
        (8000, 16000, 64000),
        ((1024, 1024), (768, 1024), (1024, 768)),
        (set(), {"g"}, {"v"}, {"g", "v"}),
    ):
        models = [
            batches.Model(name, ModelBudget(window=size, output=out, margin=512))
            for name, out in zip(("g", "v"), outputs, strict=True)
        ]
        rows = [dict(line_no=1, text="有效订单需已出票且非测试单。", section_id="s")]
        args = ({}, rows, [dict(title="定义", start_line=1, level=1)], "v", "sha", "url", models)
        prior = batches.plan_for_task(*args, None)
        flags = dict(disable_thinking_models=disabled)
        assert batches.plan_for_task(*args, prior[2], **flags) == prior
        updated = batches.plan_for_task(*args, prior[2], renew_verifier=True, **flags)
        assert updated[1] == prior[1]
        fresh = batches.plan_for_task(*args, None, **flags)
        for phase, model, output in zip(("generate", "verify"), models, outputs, strict=True):
            before, after, new = (
                model.check(phase, parts[0].payload(source))
                for source, parts, _ in (prior, updated, fresh)
            )
            changed = phase == "verify" and "v" in disabled
            assert (before != after) is changed
            body, current = json.loads(after), json.loads(new)
            assert ("thinking" in body) is changed
            assert ("thinking" in current) == (model.name in disabled)
            assert body["max_tokens"] == current["max_tokens"] == output
            assert json.loads(body["messages"][1]["content"])["lines"] == rows
            instruction = body["messages"][0]["content"]
            assert "direct fields section_id, start_line, end_line" in instruction
            assert "no nested evidence" in instruction.lower()
            assert "summary_claim" in instruction
            assert "anchor bullet constraints per line" in instruction
            assert "SUM(amount)" in instruction and "SUM(...)" in instruction
            assert "Extract rows of alias/expression mapping tables" in instruction
            assert ("Preserve accurate generated mentions verbatim" in instruction) == (
                phase == "verify"
            )


def test_frozen_anchor_generations_can_replay_after_prompt_upgrades():
    # #70 aced7a4 0cf52e5. Historical plans keep the byte-exact generation request.
    for size, rule in product((16000, 64000), (None, batches.ANCHOR_RULE, batches.COMPACT_RULE)):
        budget = ModelBudget(window=size, output=1024, margin=512)
        models = [batches.Model(name, budget) for name in ("g", "v")]
        lines = [dict(line_no=1, text="订单", section_id="s")]
        sections = [dict(title="订单", start_line=1, level=1)]
        source = dict(filename="rules.md")
        prior = dict(source, anchor_rule=rule) if rule else source
        pieces = batches.plan(prior, lines, sections, *models)
        digest = batches.plan_digest(prior, "v", "sha", "url", models, pieces)
        args = (source, lines, sections, "v", "sha", "url", models, digest)
        assert batches.plan_for_task(*args) == (prior, pieces, digest)
        if rule == batches.COMPACT_RULE:
            renewed, parts, updated = batches.plan_for_task(*args, renew_verifier=True)
            assert parts == pieces and updated != digest
            assert batches.serialize_request("generate", "g", budget, **prior) == (
                batches.serialize_request("generate", "g", budget, **renewed)
            )
            assert b"summary_claim" in batches.serialize_request("verify", "v", budget, **renewed)


def test_pending_text_in_either_gateway_reply_prevents_publication(kb, monkeypatch):
    # #70 026c157. Cross-stage duplicates retain one reason and still prevent import.
    client, _ = kb
    gateway = client.app.state.zone_a_migration_client
    client.app.state.zone_a_migration_client = HttpPlatformDualModelClient()

    def complete(request, **kwargs):
        data = json.loads(json.loads(request.data)["messages"][1]["content"])
        verify = "generated_payload" in data
        respond = (
            gateway.verify_structured_candidates
            if verify
            else gateway.generate_structured_candidates
        )
        answer = respond(**data)
        answer["pending_verification_items"] = notes[verify]
        return BytesIO(
            json.dumps({"choices": [{"message": {"content": json.dumps(answer)}}]}).encode()
        )

    monkeypatch.setattr("urllib.request.urlopen", complete)
    for i, notes in enumerate(product(([], ["缺少范围"]), ([], ["缺少范围", "口径冲突"]))):
        task = stage(client, filename=f"note{i}.md")
        expected = list(dict.fromkeys(notes[0] + notes[1]))
        detail = client.get(f"{ZONE}/documents/{task['doc_id']}").json()["data"]
        assert [r["reason"] for r in detail["pending_verification_items"]] == expected
        assert bool(task["candidate_manifest_sha256"]) == (not expected)
        assert (task["status"] == "verify_warning") == bool(expected)


def test_truncated_and_over_budget_responses_never_become_successful_receipts(monkeypatch):
    # #70 cbf871c, 3ea06b9. Even parseable JSON must be rejected on length.
    client = HttpPlatformDualModelClient()
    budget = ModelBudget(window=16000, output=1024, margin=512)

    def respond(request, timeout):
        assert 49 < timeout < 120
        return BytesIO(
            json.dumps(
                dict(
                    choices=[dict(finish_reason=finish, message=dict(content=body))],
                    usage=dict(completion_tokens=used),
                )
            ).encode()
        )

    monkeypatch.setattr("urllib.request.urlopen", respond)
    for phase, finish, used, body in product(
        ("generate", "verify"), (None, "stop", "length", "error"), (1023, 1024, 1025), ("{}", "{")
    ):
        call = getattr(client, f"{phase}_structured_candidates")
        kwargs = dict(
            base_url="https://fixture.invalid",
            api_key="fixture",
            model="offline",
            budget=budget,
            call_id="trial",
        )
        if used > budget.output or finish == "length":
            code = "MIGRATION_MODEL_OUTPUT_LIMIT"
        elif finish == "error":
            code = "MIGRATION_MODEL_INVALID_RESPONSE"
        elif body == "{":
            code = "MIGRATION_MODEL_INVALID_JSON"
        else:
            assert call(**kwargs) == {}
            continue
        with pytest.raises(DualModelCallError) as exc:
            call(**kwargs)
        assert (exc.value.stage, exc.value.code) == (phase, code)


def _interrupted(complete, calls, phase, code, persistent):
    def fail_first(**kw):
        calls.append(kw)
        if persistent or len(calls) == 1:
            raise DualModelCallError(stage=phase, code=code, message=code)
        return complete(**kw)

    return fail_first


def test_each_retriable_error_has_bounded_attempts_and_preserves_prior_stage(kb):
    # 3ea06b9 c47ac76 c1507ee. Each combination exercises a fresh, real upload.
    client, config = kb
    config.zone_a_model_budgets = {
        name: ModelBudget(window=1_000_000, output=limit, margin=8192)
        for name, limit in (("qwen-plus", 393216), ("qwen-max", 131072))
    }
    config.zone_a_retry_low_effort_models = {"qwen-max"}
    errors = ("MIGRATION_MODEL_INVALID_JSON", "MIGRATION_MODEL_OUTPUT_LIMIT")
    for index, (phase, code, persistent) in enumerate(
        product(("generate", "verify"), errors, (False, True))
    ):
        calls = []
        gateway = client.app.state.zone_a_migration_client = Batches()
        method = f"{phase}_structured_candidates"
        complete = getattr(gateway, method)

        setattr(gateway, method, _interrupted(complete, calls, phase, code, persistent))
        task = stage(client, "订单已出票\n" * 80, filename=f"retry{index}.md")
        assert 2 <= len(calls) <= (2 if code == errors[0] else 5)
        assert len({c["call_id"] for c in calls}) == len(calls)
        assert calls[0]["budget"].output == (393216 if phase == "generate" else 131072)
        if phase == "verify":
            assert len(gateway.generate_calls) == 1
            assert all(c["generated_payload"] == calls[0]["generated_payload"] for c in calls)
        if persistent:
            assert task["error_code"] == code
            setattr(gateway, method, complete)
            path = f"{ZONE}/migration-tasks/{task['task_id']}"
            retry = client.post(path + "/retry")
            retry.raise_for_status()
            if phase == "generate" and code == "MIGRATION_MODEL_OUTPUT_LIMIT":
                resumed = retry.json()["data"]["batches"]
                assert len(resumed) == len(task["batches"]) > 1
                assert all(batch["stage"] == "pending" for batch in resumed)
            task = client.post(path + "/run").json()["data"]
            if phase == "verify":
                assert len(gateway.generate_calls) == 1
        assert task["stage"] == "staged_candidate"


def test_single_unsuccessful_generation_can_be_replanned_without_partial_receipts(kb):
    # #70 36bf2e3. Explicit retry is free to replace a single unsuccessful plan.
    client, _ = kb
    code = "MIGRATION_MODEL_OUTPUT_LIMIT"
    for i, text in enumerate(("订单", "范围" * 8)):
        gateway = client.app.state.zone_a_migration_client = Batches()
        complete = gateway.generate_structured_candidates
        gateway.generate_structured_candidates = _interrupted(complete, [], "generate", code, True)
        task = stage(client, text, filename=f"single{i}.md")
        assert task["error_code"] == code and len(task["batches"]) == 1
        path = f"{ZONE}/migration-tasks/{task['task_id']}"
        gateway.generate_structured_candidates = complete
        assert client.post(path + "/retry").json()["data"]["batches"] == []
        assert client.post(path + "/run").json()["data"]["stage"] == "staged_candidate"
        assert len(gateway.generate_calls) == len(gateway.verify_calls) == 1


def test_retry_limits_are_independent_and_survive_checkpoint_reentry(kb):
    # 2a96a64 c47ac76. JSON retries belong to the task, validation retries to the request.
    client, _ = kb
    factory = create_session_factory(client.app.state.engine)
    errors = {"shape": "MODEL_RESPONSE_INVALID", "json": "MIGRATION_MODEL_INVALID_JSON"}

    def exercise(task_id, attempts):
        sent = []

        def send(key):
            outcome = attempts[len(sent)]
            sent.append(key)
            if outcome == "json":
                raise DualModelCallError(stage="extract", code=errors[outcome], message=outcome)
            return {"ok": True} if outcome == "ok" else {}

        def invoke(request):
            return Checkpoints(factory, task_id, 1, "plan").invoke_call(
                1,
                "extract",
                "primary",
                "primary",
                sha256(request).hexdigest(),
                lambda: None,
                send,
                validate_fn=lambda reply: reply["ok"],
            )

        if attempts[-1] == "ok":
            assert invoke(b"a") == invoke(b"a") == {"ok": True}
        else:
            with pytest.raises(DualModelCallError) as caught:
                invoke(b"a")
            assert caught.value.code == errors[attempts[-1]]
        assert len(set(sent)) == len(sent) == len(attempts)
        with factory() as db:
            assert db.get(ZoneAMigrationTask, task_id).outstanding_call_id is None
            assert [db.get(ZoneAMigrationCall, key).error_code for key in sent] == [
                errors.get(step) for step in attempts
            ]
        attempts.extend(["shape", "ok"])
        assert invoke(b"b") == {"ok": True} and len(sent) == len(attempts)
        if "json" in attempts:
            attempts.append("json")
            with pytest.raises(DualModelCallError) as caught:
                invoke(b"c")
            assert caught.value.code == errors["json"] and len(sent) == len(attempts)

    # Stop a trace on success or repetition of the same failure.
    traces = set()
    for trial in product((*errors, "ok"), repeat=3):
        for i, step in enumerate(trial):
            if step == "ok" or step in trial[:i]:
                traces.add(trial[: i + 1])
                break
    for index, trial in enumerate(sorted(traces)):
        response = client.post(
            ZONE + "/documents",
            files=[("files", (f"source{index}.md", b"Orders", "text/markdown"))],
        )
        exercise(response.json()["data"]["items"][0]["task_id"], list(trial))


def test_redaction_rechecks_each_ledger_field_and_rolls_back_the_whole_write(env):
    # 8d642f6. Reuse real extract, inventory and audit receipts from a single source.
    task, _ = run(env)
    assert task["stage"] == "staged_candidate"
    factory = create_session_factory(env[0].app.state.engine)
    task_id = task["task_id"]
    with factory() as db:
        raw = db.get(ZoneAMigrationBatch, (task_id, 1)).verified_json
        original = json.loads(raw)["_restriction_ledger"]
        (key,) = [k for k, entry in original.items() if entry[0] == "extract"]
        body = db.get(ZoneAMigrationCall, key).response_json
    assert len(original) >= 3 and all(len(entry) == 6 for entry in original.values())

    def redact(answer):
        if "sources" in answer:
            answer["sources"][0]["claims"][0]["claim"] = "已隐去"
        return answer

    cases = [(None, None), ("extra", None), *product(original, [None, *range(6)])]
    for prefix, (damaged, field) in product(("", "extract"), cases):
        with factory() as db:
            checkpoint = Checkpoints(factory, task_id, 1, "plan")
            batch = db.get(ZoneAMigrationBatch, (task_id, 1))
            assert batch.verified_json == raw
            entries = json.loads(raw)["_restriction_ledger"]
            if damaged == "extra":
                entries[damaged] = entries[key].copy()
            elif damaged is not None:
                if field is None:
                    entries.pop(damaged)
                else:
                    entries[damaged][field] = "changed"
            batch.verified_json = json.dumps({"_restriction_ledger": entries})
            db.flush()
            if damaged and (not prefix or damaged == key):
                with pytest.raises(DualModelCallError) as failure, db.begin_nested():
                    checkpoint._redact_receipts(db, redact, prefix)
                assert failure.value.code == "CHECKPOINT_INCOMPLETE"
                db.expire_all()
                assert db.get(ZoneAMigrationCall, key).response_json == body
            else:
                checkpoint._redact_receipts(db, redact, prefix)
                db.expire_all()
                updated = db.get(ZoneAMigrationCall, key).response_json
                assert "已隐去" in updated and updated != body
                entries[key][5] = sha256(updated.encode()).hexdigest()
            assert json.loads(batch.verified_json) == {"_restriction_ledger": entries}


def test_direct_locations_have_one_owner_and_feedback_keeps_each_distinct_line():
    # 385e8e3 74e1ddc. A boolean flag is compatible with a flat anchor.
    for line, mode, pending in product(
        (1, 2), (True, False, "nested", "partial", "overlap", "outside"), (False, True)
    ):
        piece, gen, checked = window(1, ["订单", "订单"], "订单", "订单", line - 1)
        item = checked["verified_mentions"][0].copy()
        checked["verified_mentions"] = [item]
        if type(mode) is bool:
            item["direct"] = mode
        else:
            item["direct"] = {k: item.pop(k) for k in review.ANCHOR}
            if mode == "partial":
                item["direct"].pop("section_id")
            if mode == "overlap":
                item["start_line"] = line
            if mode == "outside":
                item["direct"]["end_line"] = 3
        if pending:
            notes = [dict(item="口径冲突", start_line=n, severity="info") for n in (1, 2)]
            gen["pending_verification_items"] = notes[:1]
            checked["pending_verification_items"] = notes
            checked["verification_diffs"] = ["未覆盖", {"detail": "缺字段"}, "未覆盖"]
        generated, verified, warnings = batches.combine([(piece, gen, checked)])
        valid = mode in (True, False, "nested")
        assert bool(warnings) == (pending or not valid)
        assert [m["start_line"] for m in verified["verified_mentions"]] == ([line] if valid else [])
        result = audit_dual_model_outputs(
            project_id="p",
            project_type="warehouse",
            doc_id="d",
            version_id="v",
            content_sha256="a" * 64,
            parser_version="v2",
            normalized_text="订单\n订单",
            lines=piece.lines,
            sections=[dict(section_id="s")],
            parser_warnings=[],
            generated_payload=generated,
            verification_payload=verified,
        )
        assert (result["final_status"] == "verify_warning") == (pending or not valid)
        if pending:
            assert [
                (q["start_line"], q["reason"]) for q in result["pending_verification_items"]
            ] == [(1, "口径冲突"), (2, "口径冲突")]
            messages = [d["message"] for d in result["verification_diffs"]]
            assert messages.count("未覆盖") == messages.count("缺字段") == 1


def test_candidate_and_verified_claim_each_require_every_line_of_the_declared_section():
    # 1b11b4d / 4f718e4. Matching endpoints cannot conceal a different interior section.
    spans = [(1, 1), (1, 3), (2, 3), (0, 1), (2, 4), (3, 2)]
    for sections, candidate, claim in product(product(("s", "t"), repeat=3), spans, spans):
        piece, gen, checked = window(1, ["订单"] * 3, "订单", "订单")
        for row, section in zip(piece.lines, sections, strict=True):
            row["section_id"] = section
        gen["candidates"][0].update(start_line=candidate[0], end_line=candidate[1])
        for item in [*gen["mentions"], *checked["verified_mentions"]]:
            item.update(start_line=claim[0], end_line=claim[1])
        result = audit_dual_model_outputs(
            project_id="p",
            project_type="warehouse",
            doc_id="d",
            version_id="v",
            content_sha256="a" * 64,
            parser_version="v2",
            normalized_text="订单\n订单\n订单",
            lines=piece.lines,
            sections=[dict(section_id=k) for k in ("s", "t")],
            parser_warnings=[],
            generated_payload=gen,
            verification_payload=checked,
        )
        invalid = {
            f"diff_{kind}_anchor_0"
            for kind, (start, end) in (("cand", candidate), ("ment", claim))
            if not 1 <= start <= end <= 3 or "t" in sections[start - 1 : end]
        }
        assert {d["diff_id"] for d in result["verification_diffs"]} == invalid
        assert (result["final_status"] == "verify_warning") == bool(invalid)
        if not invalid:
            identity = dict(gen["mentions"][0], start_offset=None, end_offset=None)
            encoded = json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
            assert result["verified_mentions"][0]["claim_sha256"] == sha256(encoded).hexdigest()


def test_template_guidance_only_cites_whole_owned_rows():
    # 8a401a6 22ea198. Business conflict next to metadata remains an independent line.
    lines = [
        "## 置信度",
        "- 表达式归一化可能丢失边界情况",
        "- 表达式归一化可能丢失边界情况，退票是否扣减有冲突",
        "| [产品](product.md) | 净额… |",
        "| event_date >= '<time>' | 时间筛选(值仅示例) |",
    ]
    rows = [dict(line_no=i, text=t) for i, t in enumerate(lines, 1)]
    index = review.build_template_index(rows)
    for mask in range(1 << len(lines)):
        whole = {i + 1 for i in range(len(lines)) if mask & (1 << i)}
        guidance = review.render_template_guidance(index, whole_line_numbers=whole)
        for label, line in (("来源声明", 2), ("导航预览", 4), ("动态参数", 5)):
            assert (f"{label}行=[{line}]" in guidance) == (line in whole)
        assert "3" not in guidance and "product.md" not in guidance


def test_semantic_requests_include_metadata_and_frequency_rows_with_original_positions(env):
    # bd819d0 2a96a64. Inspect the actual model inputs at the migration boundary.
    for count in (1, 11, 20):
        env[2].calls.clear()
        lines = [
            "# 表格元数据",
            "- 生成时间：2026-10-01 06:30",
            "## 使用频次",
            "| 看板 | 查询次数 | 最近使用 |",
            "|---|---|---|",
            *(f"| 订单📄{i} | {i + 1} | 2026-08-19 |" for i in range(count)),
        ]
        task, _ = run(env, "\n".join(lines))
        assert not task["error_code"], task
        sources = [p["sources"] for stage, _, p in env[2].calls if stage == "extract"]
        assert sources and all(1 <= len(batch) <= 16 for batch in sources)
        seen = [(n, t) for batch in sources for s in batch for n, t in s["rows"]]
        assert seen == list(enumerate(lines, 1))


def test_only_a_complete_local_proof_can_discharge_an_exact_question():
    # 334ccea 22ea198 da5cfcb. A context row never grants a proof number.
    for reason, own, confirmed, status in product(
        ("column_exists", "link_exists", "parameter_marker"),
        (False, True),
        ([], [1], [1, 1], [True], [2]),
        ("ok", "warning"),
    ):
        piece, generated, verified = window(2, ["SUM(net_amt)"], "金额", "订单金额")
        piece.context.append(dict(line_no=1, text="字段清单"))
        fact = dict(proof=1, reason=reason, line=2 if own else 1)
        exact = dict(proof=1, reason=reason)
        pending = [
            exact,
            dict(exact, note="另一条业务限制"),
            dict(reason="口径冲突", severity="info"),
        ]
        generated["pending_verification_items"] = pending
        verified.update(confirmed_proofs=confirmed, status=status)
        result = references.reconcile(piece, generated, verified, [fact])
        accepted = own and confirmed == [1] and type(confirmed[0]) is int and status == "ok"
        assert result["pending_verification_items"] == pending[int(accepted) :]
        assert generated["pending_verification_items"] == pending


def test_corroborated_business_questions_require_two_distinct_owned_quotes():
    # 66ac1be. Confirmation refers to a pending decision, never to an unowned quote.
    for status, approvals, quote, truncated, fragment in product(
        ("ok", "warning"),
        ([], [1], [1, 1], [2], [True]),
        ("按净额", "按总额", "缺失"),
        (False, True),
        (False, True),
    ):
        piece, gen, checked = window(1, ["按总额", "按净额"], "销售额", "按总额")
        if fragment:
            piece.lines[1].update(start_offset=0, end_offset=3)
        choice = dict(kind="calculation", first="按总额", second=quote, question="销售额如何计算？")
        gen["pending_verification_items"] = [
            dict(start_line=1, end_line=2, reason="影响销售额", decision=choice)
        ]
        checked.update(status=status, confirmed_decisions=approvals, truncated=truncated)
        expected = (
            status == "warning"
            and approvals
            and all(type(i) is int and i == 1 for i in approvals)
            and quote == "按净额"
            and not truncated
            and not fragment
        )
        result = review.business_questions([(piece, gen, checked)])
        assert len(result) == int(bool(expected))
        assert len(gen["pending_verification_items"]) == 1


def test_cross_window_exceptions_are_preserved_for_a_shared_term():
    # #78 93207ba 4f718e4. Both windows must keep a governing exclusion.
    for term, exclusion, echo, confirmed in product(
        ("费用", "订单金额"), ("不含税", "不含测试单"), (False, True), (False, True)
    ):
        start = term + exclusion
        end = term + (exclusion + "，" if echo else "") + "按月结算"
        for gap, split in ((0, 3), (2, 3), (2, 4), (2, 5)):
            lines = [start, "说明", "结尾", *(["规则"] * gap), "正文", "流程", end]
            left = window(1, lines[:split], term, start)
            right = window(split + 1, lines[split:], term, end, len(lines) - split - 1)
            if not confirmed:
                right[2]["boundary_status"] = "warning"
            _, result, _ = batches.combine([left, right])
            codes = {d["code"] for d in result["verification_diffs"]}
            assert ("CROSS_BATCH_EXCEPTION" in codes) == (not echo or not confirmed)
            assert ("BOUNDARY_UNCONFIRMED" in codes) == (not confirmed)


@settings(derandomize=True, max_examples=100)
@given(
    st.lists(st.sampled_from(("正文", "", " ", "\t", "例外")), min_size=1, max_size=12),
    st.sampled_from(("forward", "reverse", "overlap")),
)
def test_disjoint_coverage_allows_only_whole_blank_gaps(gap, order):
    # da5cfcb 4f718e4. Missing substantive lines cannot disappear at a piece boundary.
    left = window(1, ["生效", *gap, "附录"], "生效", "订单范围")
    right = window(len(gap) + 3, ["文末"], "附注", "说明")
    (span,) = left[2]["covered_ranges"]
    spans = [dict(span, end_line=1), dict(span, start_line=span["end_line"])]
    if order == "reverse":
        spans.reverse()
    elif order == "overlap":
        spans[1]["start_line"] = 1
    left[2]["covered_ranges"] = spans
    _, verified, _ = batches.combine([left, right])
    codes = {diff["code"] for diff in verified["verification_diffs"]}
    complete = order == "forward" and not any(row.strip() for row in gap)
    assert ("SOURCE_COVERAGE_MISMATCH" not in codes) is complete


def test_navigation_is_scoped_to_verified_local_rows_outside_fences():
    # 8a401a6 22ea198 1785ed3 f8a4d1e. Labels alone cannot authorize a preview.
    for heading, fence, extension, target in product(
        ("导航目录", "业务定义"), ("", "```", "~~~"), (None, 2), (False, True)
    ):
        lines = [f"## {heading}", fence, "| [库存](stock.md) | 已冻结数量… |", fence]
        rows = [dict(line_no=i, text=t) for i, t in enumerate(lines, 1)]
        link = dict(reason="link_exists", line=3, path="stock.md", extension_line=extension)
        notes = notices.collect(rows, [link] if target else [], [])
        previews = [n["start_line"] for n in notes if n["code"] == "NAVIGATION_PREVIEW"]
        valid = heading == "导航目录" and not fence and target and extension is not None
        assert previews == ([3] if valid else [])


def test_preview_guard_checks_every_overlapping_line_in_both_protocols():
    # 1785ed3, f8a4d1e. Interior, repeated and out-of-order preview locations count once.
    mentions = [
        dict(
            start_line=a,
            end_line=b,
            statement_type="definition",
            triage_category="DEFINITIONAL",
            mention_role="primary_def",
            summary_claim="订单数据",
        )
        for a, b in product(range(1, 7), repeat=2)
    ]
    for legacy, flags in product((False, True), product((False, True), repeat=5)):
        selected = [i for i, enabled in enumerate(flags, 1) if enabled]
        notes = [dict(code="NAVIGATION_PREVIEW", start_line=n) for n in reversed(selected * 2)]
        notes.extend(
            [dict(code="SCHEMA", start_line=6), dict(code="NAVIGATION_PREVIEW", start_line=True)]
        )
        reply = dict(verified_mentions=mentions, verification_diffs=[])
        notices.guard(reply, notes, legacy=legacy)
        expected = [
            (m["start_line"], m["end_line"], "PREVIEW_AS_DEFINITION")
            for m in mentions
            if any(m["start_line"] <= n <= m["end_line"] for n in selected)
        ]
        actual = [(d["start_line"], d["end_line"], d["code"]) for d in reply["verification_diffs"]]
        assert actual == expected
