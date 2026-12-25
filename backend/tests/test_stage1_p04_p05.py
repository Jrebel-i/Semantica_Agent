import json
from hashlib import sha256
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from test_document_snapshots import ZONE
from test_stage1_adaptive_execution import error
from test_stage1_adaptive_execution import gateway as gateway
from test_stage1_obligation_repair import A, claim, mixed, resume, stop_after_retry, stop_before
from test_stage1_semantic_v2 import BUDGET, MODELS, upload
from test_stage1_semantic_v2 import env as env

from semantica_agent.modules.documents import semantic_migration as migration
from semantica_agent.modules.documents import semantic_repair as repair
from semantica_agent.modules.documents.batches import Piece
from semantica_agent.modules.documents.checkpoints import STAGE1_BEHAVIORAL_REVISION
from semantica_agent.modules.documents.models import (
    ZoneAMigrationBatch,
    ZoneAMigrationCall,
    ZoneAMigrationTask,
)
from semantica_agent.modules.documents.semantic_spans import group_spans
from semantica_agent.modules.documents.semantic_wire import (
    Stage1ExtractWireV3,
    materialize_extract_v3,
)
from semantica_agent.modules.iam.models import AuthAuditLog
from semantica_agent.semantic_audit.diagnostics import classify_validation_error
from semantica_agent.semantic_audit.wire import EvidenceIndex


@pytest.mark.parametrize(
    "change,code",
    [
        (dict(target_ids=["private_source"]), "patch_target_coverage"),
        (dict(remove_mentions=["m2"]), "patch_unauthorized_write"),
        (dict(remove_mentions=["m1", "m1"]), "patch_conflicting_write"),
        (dict(source_id="private_source"), "patch_invalid_attribution"),
        (
            dict(
                add_questions=[
                    dict(
                        category="condition",
                        question="Which applies?",
                        impact="Scope",
                        left_line=1,
                        right_line=2,
                    )
                ]
                * 2
            ),
            "patch_duplicate_question",
        ),
    ],
)
def test_closed_diagnostic(change, code):
    spans, index, original, plan, components = sample(2)
    _, decode = repair.repair_request(components[:1], original, index)
    row = dict(source_id=A, target_ids=["t1"]) | change
    with pytest.raises(repair.PatchValidationError) as exc:
        repair.apply_valid_patches(
            original=original,
            patches=[decode(dict(patches=[row]), True)],
            plan=plan,
            spans=spans,
            version_id="v",
            strict=True,
        )
    assert classify_validation_error(exc.value) == code


@pytest.mark.parametrize("resolution", ["UNRESOLVED", "SKIPPED_NON_SEMANTIC"])
def test_surviving_claim_blocks_disposition_change(resolution):
    spans, index, original, plan, components = sample(2)
    payload, decode = repair.repair_request(components[:1], original, index)
    payload["source_constraints"][0]["allowed_resolutions"].append(resolution)
    row = dict(
        source_id=A,
        target_ids=["t1"],
        remove_mentions=["m1"],
        resolution=resolution,
        reason="reason",
    )
    with pytest.raises(repair.PatchValidationError) as exc:
        repair.apply_valid_patches(
            original=original,
            patches=[decode(dict(patches=[row]), True)],
            plan=plan,
            spans=spans,
            version_id="v",
            strict=True,
        )
    assert classify_validation_error(exc.value) == "patch_conflicting_resolution"


def sample(count):
    spans = group_spans(
        Piece([dict(line_no=i, section_id="s", text=str(i)) for i in range(1, count + 1)], []), 1
    )
    index = EvidenceIndex(spans)
    original = materialize_extract_v3(
        Stage1ExtractWireV3(
            sources=[dict(source_id=A, claims=[claim(str(i), i) for i in range(1, count + 1)])]
        ),
        version_id="v",
        spans=spans,
        evidence=index,
    )
    base = repair.digest(original.model_dump())
    targets = tuple(
        repair.RepairTarget(
            str(i),
            A,
            ("UNSUPPORTED_CLAIM",),
            (),
            (m.mention_id,),
            (),
            (),
            (repair.resolved(spans[0], m),),
            (),
            base,
        )
        for i, m in enumerate(original.mentions)
    )
    plan = repair.RepairPlan(1, 1, base, frozenset(), frozenset([A]), targets, base, base, base)
    components = [repair.RepairComponent(t.target_id, (t,), t.records, ()) for t in targets]
    return spans, index, original, plan, components


def test_surviving_claims_restrict_resolutions():
    _, index, original, _, components = sample(2)
    payload, _ = repair.repair_request(components[:1], original, index)
    target = payload["targets"][0]
    assert target["component_id"] == components[0].component_id
    assert target["permitted_operations"] == [
        "add_mentions",
        "add_candidates",
        "add_questions",
        "replace_mentions",
        "remove_mentions",
    ]
    assert payload["source_constraints"] == [
        dict(
            source_id=A,
            allowed_resolutions=["KEEP", "EXTRACTED"],
            writable_mentions=["m1"],
            writable_candidates=[],
            writable_questions=[],
        )
    ]
    full, _ = repair.repair_request(components, original, index)
    assert full["source_constraints"][0]["allowed_resolutions"] == [
        "KEEP",
        "EXTRACTED",
        "SKIPPED_NON_SEMANTIC",
        "UNRESOLVED",
    ]


@pytest.mark.parametrize("resolution", ["SKIPPED_NON_SEMANTIC", "UNRESOLVED"])
def test_consolidation(resolution):
    spans, index, original, _, components = sample(3)
    _, decode = repair.repair_request(components, original, index)
    patches = [
        dict(
            source_id=A,
            target_ids=[f"t{i}"],
            remove_mentions=[f"m{i}"],
            resolution=resolution,
            reason=r,
        )
        for i, r in enumerate([" z ", "a", "z"], 1)
    ]
    for rows in (patches, patches[::-1]):
        result, *_ = repair._apply_batch(original, decode(dict(patches=rows), True), spans, "v")
        assert (
            result.source_coverage[0].skip_reason or result.unresolved_items[0].reason
        ) == "a；z"
    patches[0]["resolution"] = "EXTRACTED"
    with pytest.raises(repair.PatchValidationError, match="patch_conflicting_resolution"):
        repair._apply_batch(original, decode(dict(patches=patches), True), spans, "v")


def policy():
    model = SimpleNamespace(
        role="primary", model="test", window=BUDGET, wire_limit=1000000, disable_thinking=True
    )
    return SimpleNamespace(primary=model, verifiers=[], base_url="test", policy_digest="test")


@pytest.mark.parametrize(
    "count,budget,deps,expected",
    [
        (2, 4, 0, [1, 1]),
        (2, 24, 11, [1, 1]),
        (3, 1, 0, [3]),
        (8, 24, 0, [2, 2, 2, 2]),
        (4, 10, 0, [1, 1, 2]),
        (2, 3, 0, [2]),
        (8, 12, 0, [2, 2, 2, 2]),
        (8, 32, 3, [4, 4]),
    ],
)
def test_dispatch_waves(monkeypatch, count, budget, deps, expected):
    spans, index, original, plan, components = sample(count)
    checkpoints = SimpleNamespace(limits={"stage1_max_repair_calls_per_piece": budget})
    runner = migration.Runner(checkpoints, None, policy(), "v", number=1)
    runner.evidence = index
    sizes = []

    def dispatch(model, stage, request, *args, **kwargs):
        payload = request[0]["payload"]
        assert not payload["execution"]["path"]
        sizes.append(len(payload["targets"]))

    monkeypatch.setattr(runner, "invoke", dispatch)
    components = [
        repair.RepairComponent(
            c.component_id, c.targets, c.writable_records, plan.targets[0].evidence * deps
        )
        for c in components
    ]
    runner.execute_repair_plan(plan, components, original, spans, "knowledge_only")
    assert sizes == expected
    sizes.clear()
    atomic = repair.RepairComponent(
        "all", plan.targets, frozenset.union(*(c.writable_records for c in components)), ()
    )
    runner.execute_repair_plan(plan, [atomic], original, spans, "knowledge_only")
    assert sizes == [count]


@pytest.mark.parametrize(
    "counts,budget,expected",
    [
        ([6, 6, 6, 1, 1, 1, 1, 1], 4, [6, 6, 6, 5]),
        ([6, 6, 1, 1, 1, 1, 1, 1, 2, 4], 4, [6, 6, 6, 6]),
        ([1, 1, 1, 1, 1, 1, 2, 4, 4, 4], 4, [6, 6, 4, 4]),
        ([6, 6, 4, 4, 2, 2], 4, [6, 6, 6, 6]),
        ([4, 4, 4, 4, 2, 2, 2, 2], 4, [6, 6, 6, 6]),
        ([4, 4, 2, 2], 2, [6, 6]),
    ],
)
def test_heterogeneous_waves_fit_four_calls(monkeypatch, counts, budget, expected):
    spans, index, original, plan, _ = sample(sum(counts))
    components = []
    offset = 0
    for i, size in enumerate(counts):
        targets = plan.targets[offset : offset + size]
        records = frozenset.union(*(target.records for target in targets))
        components.append(repair.RepairComponent(str(i), targets, records, ()))
        offset += size
    checkpoints = SimpleNamespace(limits={"stage1_max_repair_calls_per_piece": budget})
    runner = migration.Runner(checkpoints, None, policy(), "v", number=1)
    runner.evidence = index
    sizes = []

    def dispatch(model, stage, request, *args, **kwargs):
        sizes.append(len(request[0]["payload"]["targets"]))

    monkeypatch.setattr(runner, "invoke", dispatch)
    runner.execute_repair_plan(plan, components, original, spans, "knowledge_only")
    assert sizes == expected


def test_single_wave_packing_uses_actual_repair_stage_name(monkeypatch):
    spans, index, original, plan, components = sample(2)
    payload, _ = repair.repair_request(components, original, index)
    model = policy().primary
    node = migration.RequestNode(
        "repair",
        model.role,
        "1:repair",
        "",
        1,
        tuple(s.interval() for s in spans),
        repair.digest([plan.identity(), payload]),
        0,
    )
    checkpoints = SimpleNamespace(limits={"stage1_max_repair_calls_per_piece": 1}, digest="")
    runner = migration.Runner(checkpoints, None, policy(), "v", number=1)
    runner.evidence = index
    params, _, _ = migration._request(
        model,
        "repair",
        runner.repair_payload(payload),
        execution=node.execution_meta(""),
        patch_schema=migration.KnowledgeRepairWireV3,
    )
    exact_bytes = len(migration.serialize_semantic_request(**params))
    check = type(BUDGET).check

    def exact_limit(self, request):
        return check(
            self.model_copy(update=dict(window=self.output + self.margin + exact_bytes)), request
        )

    monkeypatch.setattr(type(BUDGET), "check", exact_limit)
    sizes = []
    monkeypatch.setattr(
        runner,
        "invoke",
        lambda m, s, req, *a, **kw: sizes.append(len(req[0]["payload"]["targets"])),
    )
    runner.execute_repair_plan(plan, components, original, spans, "knowledge_only")
    assert sizes == [2]


def sample_weighted(write_counts, *, extra_texts=None):
    lines = []
    line_no = 1
    comp_lines = []
    for i, w in enumerate(write_counts):
        pad = extra_texts[i] if extra_texts else ""
        start = line_no
        for j in range(w):
            lines.append(
                dict(
                    line_no=line_no,
                    section_id=f"s{i}",
                    text=f"c{i}_m{j}_{pad}" if pad else f"c{i}_m{j}",
                )
            )
            line_no += 1
        comp_lines.append((start, line_no - 1))
    spans = group_spans(Piece(lines, []), 1)
    index = EvidenceIndex(spans)
    original = materialize_extract_v3(
        Stage1ExtractWireV3(
            sources=[
                dict(
                    source_id=spans[i].source_id,
                    claims=[
                        claim(
                            f"c{i}_m{j}_{extra_texts[i]}"
                            if extra_texts and extra_texts[i]
                            else f"c{i}_m{j}",
                            start + j,
                        )
                        for j in range(end - start + 1)
                    ],
                )
                for i, (start, end) in enumerate(comp_lines)
            ]
        ),
        version_id="v",
        spans=spans,
        evidence=index,
    )
    by_source = {
        spans[i].source_id: [
            m for m in original.mentions if spans[i].contains(m.start_line, m.end_line)
        ]
        for i in range(len(write_counts))
    }
    base = repair.digest(original.model_dump())
    targets = tuple(
        repair.RepairTarget(
            str(i),
            spans[i].source_id,
            ("UNSUPPORTED_CLAIM",),
            (),
            tuple(m.mention_id for m in by_source[spans[i].source_id]),
            (),
            (),
            (repair.resolved(spans[i], spans[i]),),
            (),
            base,
        )
        for i in range(len(write_counts))
    )
    plan = repair.RepairPlan(
        1,
        1,
        base,
        frozenset(),
        frozenset(s.source_id for s in spans),
        targets,
        base,
        base,
        base,
    )
    components = [repair.RepairComponent(t.target_id, (t,), t.records, ()) for t in targets]
    return spans, index, original, plan, components


def _serialized_pair_bytes(runner, plan, original, spans, index, pair_components, stage_name):
    pair_payload, _ = repair.repair_request(pair_components, original, index)
    keys = {s["id"] for s in pair_payload["sources"]}
    owned = [s for s in spans if s.source_id in keys]
    node = migration.RequestNode(
        "repair",
        policy().primary.role,
        f"1:{stage_name}",
        "",
        1,
        tuple(s.interval() for s in owned),
        repair.digest([plan.identity(), pair_payload]),
        0,
    )
    params, _, _ = migration._request(
        policy().primary,
        "repair",
        runner.repair_payload(pair_payload),
        execution=node.execution_meta(""),
        patch_schema=migration.KnowledgeRepairWireV3,
    )
    return len(migration.serialize_semantic_request(**params))


def test_exact_complexity_packing_and_closed_audit_diagnostics(monkeypatch):
    from semantica_agent.semantic_audit.diagnostics import (
        classify_validation_error,
        is_repair_correction_code,
    )

    for write_counts, extra_texts, budget, expected_waves in (
        ([12, 10, 5, 3, 3, 3], None, 2, 2),
        ([8, 6, 6, 5, 5, 4, 4, 4, 4, 4, 4, 3, 3, 3, 3], None, 4, 4),
        ([10, 6, 6, 5, 4, 4, 4, 4, 4, 4, 3, 3, 3, 3, 3], None, 4, 4),
        ([6, 5] + [4] * 4 + [3] * 10 + [2, 1], ["a" * i for i in range(18)], 4, 4),
    ):
        spans, index, original, plan, components = sample_weighted(
            write_counts, extra_texts=extra_texts
        )
        runner = migration.Runner(
            SimpleNamespace(limits={"stage1_max_repair_calls_per_piece": budget}, digest=""),
            None,
            policy(),
            "v",
            number=1,
        )
        runner.evidence = index
        waves = []
        monkeypatch.setattr(
            runner,
            "invoke",
            lambda m, s, req, *a, out=waves, **kw: out.append(len(req[0]["payload"]["targets"])),
        )
        runner.execute_repair_plan(plan, components, original, spans, "knowledge_only")
        assert len(waves) == expected_waves and sum(waves) == len(write_counts)

    spans_hb, index_hb, original_hb, plan_hb, comps_hb = sample_weighted(
        [10, 10, 10, 10],
        extra_texts=["A" * 40, "B" * 20, "C" * 20, ""],
    )
    runner_hb = migration.Runner(
        SimpleNamespace(limits={"stage1_max_repair_calls_per_piece": 2}, digest=""),
        None,
        policy(),
        "v",
        number=1,
    )
    runner_hb.evidence = index_hb
    ad_bytes = _serialized_pair_bytes(
        runner_hb, plan_hb, original_hb, spans_hb, index_hb, [comps_hb[0], comps_hb[3]], "repair_w1"
    )
    bc_bytes = _serialized_pair_bytes(
        runner_hb, plan_hb, original_hb, spans_hb, index_hb, [comps_hb[1], comps_hb[2]], "repair_w2"
    )
    ab_bytes = _serialized_pair_bytes(
        runner_hb, plan_hb, original_hb, spans_hb, index_hb, [comps_hb[0], comps_hb[1]], "repair_w1"
    )
    exact_hb_limit = max(ad_bytes, bc_bytes)
    assert ab_bytes > exact_hb_limit
    base_check = type(BUDGET).check
    monkeypatch.setattr(
        type(BUDGET),
        "check",
        lambda self, req: base_check(
            self.model_copy(update=dict(window=self.output + self.margin + exact_hb_limit)), req
        ),
    )
    waves_hb = []
    monkeypatch.setattr(
        runner_hb,
        "invoke",
        lambda m, s, req, *a, **kw: waves_hb.append(
            [t["component_id"] for t in req[0]["payload"]["targets"]]
        ),
    )
    runner_hb.execute_repair_plan(plan_hb, comps_hb, original_hb, spans_hb, "knowledge_only")
    assert waves_hb == [["0", "3"], ["1", "2"]]

    for writes, pair_indices, stage_name, expected_idx, budget in (
        ([10, 10] + [11] * 9, (0, 1), "repair_w1", 0, 10),
        ([10] + [11] * 9 + [10], (0, 10), "repair_w1", 0, 10),
        ([10] + [11] * 24 + [10], (0, 25), "repair_w1", 0, 25),
        ([8, 12] * 2 + [11] * 6 + [10, 11] * 4 + [11] * 8, (10, 12), "repair_w9", 8, 23),
    ):
        monkeypatch.setattr(type(BUDGET), "check", base_check)
        spans_w, index_w, original_w, plan_w, comps_w = sample_weighted(writes)
        runner_w = migration.Runner(
            SimpleNamespace(limits={"stage1_max_repair_calls_per_piece": budget}, digest=""),
            None,
            policy(),
            "v",
            number=1,
        )
        runner_w.evidence = index_w
        exact_pair_bytes = _serialized_pair_bytes(
            runner_w,
            plan_w,
            original_w,
            spans_w,
            index_w,
            [comps_w[pair_indices[0]], comps_w[pair_indices[1]]],
            stage_name,
        )
        monkeypatch.setattr(
            type(BUDGET),
            "check",
            lambda self, req, limit=exact_pair_bytes: base_check(
                self.model_copy(update=dict(window=self.output + self.margin + limit)), req
            ),
        )
        waves_w = []
        monkeypatch.setattr(
            runner_w,
            "invoke",
            lambda m, s, req, *a, out=waves_w, **kw: out.append(len(req[0]["payload"]["targets"])),
        )
        runner_w.execute_repair_plan(plan_w, comps_w, original_w, spans_w, "knowledge_only")
        assert len(waves_w) == budget and waves_w[expected_idx] == 2

    lengths_24 = [
        9,
        14,
        12,
        14,
        15,
        18,
        22,
        31,
        30,
        32,
        34,
        36,
        36,
        36,
        42,
        46,
        54,
        54,
        76,
        88,
        90,
        132,
        134,
        156,
    ]
    spans24, index24, original24, plan24, comps24 = sample_weighted(
        [4] * 24, extra_texts=["a" * n for n in lengths_24]
    )
    runner24 = migration.Runner(
        SimpleNamespace(limits={"stage1_max_repair_calls_per_piece": 6}, digest=""),
        None,
        policy(),
        "v",
        number=1,
    )
    runner24.evidence = index24
    monkeypatch.setattr(type(BUDGET), "check", base_check)
    limit24 = _serialized_pair_bytes(
        runner24,
        plan24,
        original24,
        spans24,
        index24,
        [comps24[10], comps24[11], comps24[17], comps24[18]],
        "repair_w3",
    )
    monkeypatch.setattr(
        type(BUDGET),
        "check",
        lambda self, req, limit=limit24: base_check(
            self.model_copy(update=dict(window=self.output + self.margin + limit)), req
        ),
    )
    waves24 = []
    monkeypatch.setattr(
        runner24,
        "invoke",
        lambda m, s, req, *a, out=waves24, **kw: out.append(len(req[0]["payload"]["targets"])),
    )
    runner24.execute_repair_plan(plan24, comps24, original24, spans24, "knowledge_only")
    assert len(waves24) == 6 and sum(waves24) == 24

    for writes, extra, pair_a, pair_b, stage_a, budget, deltas in (
        (
            [11] * 11 + [10] * 4,
            [""] * 13 + ["a", "a"],
            (13, 14),
            (11, 13),
            "repair_w1",
            13,
            (-1, 0, 1),
        ),
        ([10] * 26, [""] * 24 + ["a", "a"], (24, 25), (22, 24), "repair_w1", 13, (-1, 0, 1)),
        ([9] * 26, [""] * 24 + ["a", "a"], (24, 25), (22, 24), "repair_w1", 13, (-1, 0, 1)),
        (
            [10, 10, 9, 9] + [12] * 11,
            ["", "", "x" * 60, "x" * 60] + [""] * 11,
            (0, 2),
            (1, 3),
            "repair_w1",
            13,
            (0, 1, 2),
        ),
    ):
        monkeypatch.setattr(type(BUDGET), "check", base_check)
        spans_m, index_m, original_m, plan_m, comps_m = sample_weighted(writes, extra_texts=extra)
        runner_m = migration.Runner(
            SimpleNamespace(limits={"stage1_max_repair_calls_per_piece": budget}, digest=""),
            None,
            policy(),
            "v",
            number=1,
        )
        runner_m.evidence = index_m
        lim_a = _serialized_pair_bytes(
            runner_m,
            plan_m,
            original_m,
            spans_m,
            index_m,
            [comps_m[pair_a[0]], comps_m[pair_a[1]]],
            stage_a,
        )
        lim_b = _serialized_pair_bytes(
            runner_m,
            plan_m,
            original_m,
            spans_m,
            index_m,
            [comps_m[pair_b[0]], comps_m[pair_b[1]]],
            stage_a,
        )
        for delta in deltas:
            lim = max(lim_a, lim_b) + delta
            monkeypatch.setattr(
                type(BUDGET),
                "check",
                lambda self, req, limit=lim: base_check(
                    self.model_copy(update=dict(window=self.output + self.margin + limit)), req
                ),
            )
            waves_m = []
            monkeypatch.setattr(
                runner_m,
                "invoke",
                lambda m, s, req, *a, out=waves_m, **kw: out.append(
                    len(req[0]["payload"]["targets"])
                ),
            )
            runner_m.execute_repair_plan(plan_m, comps_m, original_m, spans_m, "knowledge_only")
            assert len(waves_m) == budget and sum(waves_m) == len(writes)

    for writes_r, budget_r in (
        ([10] * 22 + [12, 5, 10, 3, 3, 3], 13),
        ([9] * 22 + [12, 5, 10, 3, 3, 3], 13),
    ):
        monkeypatch.setattr(type(BUDGET), "check", base_check)
        spans_r, index_r, original_r, plan_r, comps_r = sample_weighted(writes_r)
        runner_r = migration.Runner(
            SimpleNamespace(limits={"stage1_max_repair_calls_per_piece": budget_r}, digest=""),
            None,
            policy(),
            "v",
            number=1,
        )
        runner_r.evidence = index_r
        waves_r = []
        monkeypatch.setattr(
            runner_r,
            "invoke",
            lambda m, s, req, *a, out=waves_r, **kw: out.append(len(req[0]["payload"]["targets"])),
        )
        runner_r.execute_repair_plan(plan_r, comps_r, original_r, spans_r, "knowledge_only")
        assert len(waves_r) == budget_r and sum(waves_r) == len(writes_r)

    for msg, expected in (
        ("义务关联不完整", "incomplete_obligation_link"),
        ("无效通过裁决", "invalid_pass_verdict"),
        ("义务引用重复或越界", "invalid_obligation_ref"),
        ("业务问题缺少有效证据", "invalid_question_evidence"),
    ):
        code = classify_validation_error(ValueError(msg))
        assert code == expected and is_repair_correction_code(code)
    assert is_repair_correction_code("schema:too_short")
    assert not is_repair_correction_code("schema:arbitrary_fake_error:secret_raw_text")


@pytest.mark.parametrize(
    "invalid,reason",
    [
        ("patches", "schema:too_short"),
        ("target_ids", "schema:too_short"),
        ("skip", "invalid_skip"),
        ([1, 99], "invalid_range"),
        ([2, 1], "invalid_line_order"),
        ("reserved", "invalid_patch"),
        ("candidate_limit", "invalid_candidate_count"),
        ("invalid_json", "invalid_json"),
        ("question_evidence", "invalid_question_evidence"),
    ],
)
def test_correction_guidance(env, invalid, reason):
    seen = []

    def transform(stage, model, payload, answer):
        if invalid == "candidate_limit" and stage == "extract":
            answer["sources"][1]["candidates"] = [dict(term="seed", summary="seed", lines=[2, 2])]
            return
        if stage != "repair":
            return
        seen.append(payload)
        if len(seen) == 1:
            if invalid == "patches":
                answer["patches"] = []
            elif invalid == "target_ids":
                answer["patches"][0]["target_ids"] = []
            elif isinstance(invalid, list):
                answer["patches"][0]["replace_mentions"][0]["value"]["lines"] = invalid
            elif invalid == "reserved":
                answer["_blocked_mappings"] = []
            elif invalid == "candidate_limit":
                answer["patches"][0]["add_candidates"] = [
                    dict(term=f"t{i}", summary=f"s{i}", lines=[2, 2]) for i in range(128)
                ]
            elif invalid == "invalid_json":
                error("repair", "MIGRATION_MODEL_INVALID_JSON")
            elif invalid == "question_evidence":
                answer["patches"][0]["add_questions"] = [
                    dict(
                        category="definition",
                        question="clarify scope",
                        impact="scope",
                        left_line=2,
                        right_line=4,
                    )
                ]
            else:
                answer["patches"][0].update(resolution="SKIPPED_NON_SEMANTIC", reason="skip")

    kwargs = dict(text="# Alpha\n# Same\n# Gamma\n# Same") if invalid == "question_evidence" else {}
    task, audit = mixed(env, "PASS", transform=transform, **kwargs)
    assert audit is not None, task
    assert len(seen) == 2
    assert seen[1]["correction"]["failure_code"] == reason
    assert seen[1]["correction"]["required_target_ids"] == ["t1", "t2"]


def test_noop_audit(env):
    def transform(stage, model, payload, answer):
        if stage == "repair":
            answer["patches"][0].pop("replace_mentions")

    _, audit = mixed(env, "PASS", transform=transform)
    summary = audit["semantic_audit"]["repair"]
    assert summary["successful_components"] == 1
    assert summary["ineffective_targets"] == summary["unresolved_targets"]
    assert len(summary["ineffective_targets"]) == 1
    assert summary["patch_diagnostics"] == ["patch_no_effect"]


@pytest.mark.parametrize("singleton", [False, True])
def test_corrected_window_overflow_replays_after_reconciliation(env, monkeypatch, singleton):
    client, settings, _ = env
    if singleton:
        settings.stage1_max_repair_calls_per_piece = 4
    check = type(BUDGET).check
    paths = []
    limit = None
    last_size = 0

    def limited(self, request):
        nonlocal last_size
        last_size = len(request)
        if limit is not None:
            self = self.model_copy(update=dict(window=self.output + self.margin + limit))
        return check(self, request)

    monkeypatch.setattr(type(BUDGET), "check", limited)

    def transform(stage, model, payload, answer):
        nonlocal limit
        if not stage.startswith("repair"):
            return
        if singleton:
            assert len(payload["targets"]) == 1 and not payload["execution"]["path"]
        paths.append(stage if singleton else payload["execution"]["path"])
        if len(paths) == 1:
            limit = last_size + 40
            answer["patches"][0]["target_ids"] = ["unknown"]
        if paths[-1] == ("repair_w2" if singleton else "R") and paths.count(paths[-1]) == 1:
            raise TimeoutError

    task, audit = mixed(env, "PASS", transform=transform)
    assert audit is None and task["error_code"] == "MODEL_RESULT_UNKNOWN", task
    expected = ["repair_w1", "repair_w2"] if singleton else ["", "L", "R"]
    assert paths == expected
    with Session(client.app.state.engine) as db:
        parent = db.scalars(
            select(ZoneAMigrationCall).filter_by(
                stage="repair_w1" if singleton else "repair", state="failed"
            )
        ).one()
        data = json.loads(parent.response_json)
        assert (
            data["kind"] == "validation_retry"
            and data["diagnostic"]["reason"] == "patch_target_coverage"
        )
    url = ZONE + "/migration-tasks/" + task["task_id"]
    assert (
        client.post(
            url + "/retry", params=dict(reconciled_call_id=task["outstanding_call_id"])
        ).status_code
        == 200
    )
    task, audit = resume(env, task)
    assert audit is not None and not task["error_code"], task
    assert audit["semantic_audit"]["repair"]["successful_components"] == (1 if singleton else 2)
    assert paths == expected + [expected[-1]]


@pytest.mark.parametrize("bad", ["{", "[]"])
def test_corrupt_repair_budget_receipt(env, bad):
    task, _ = mixed(env, "PASS")
    factory = sessionmaker(env[0].app.state.engine)
    with factory.begin() as db:
        row = db.scalars(select(ZoneAMigrationCall).filter_by(stage="repair")).one()
        row.response_json = bad
    checkpoints = migration.Checkpoints(factory, task["task_id"], 1, "digest")
    with pytest.raises(migration.DualModelCallError) as exc:
        checkpoints.repair_calls_used(1, before_plan={"repair_round": 1})
    assert exc.value.code == "CHECKPOINT_INCOMPLETE"


@pytest.mark.parametrize("legacy", [False, True])
def test_reconciled_timeout_allows_later_budget_replan(env, monkeypatch, legacy):
    client, settings, gateway = env
    settings.stage1_max_model_calls_per_task = 3
    gateway.mode = "timeout"
    project_id = "proj_kb" if legacy else "proj_" + "a" * 27
    if not legacy:
        response = client.post(
            "/api/v1/projects",
            json=dict(id=project_id, name="Long", type="knowledge_only", initial_members=[]),
        )
        assert response.status_code == 201, response.text
    zone = f"/api/v1/knowledge/{project_id}/zone-a"
    response = client.post(
        zone + "/documents", files=[("files", ("sample.md", b"short", "text/markdown"))]
    )
    url = zone + "/migration-tasks/" + response.json()["data"]["items"][0]["task_id"]
    task = client.post(url + "/run").json()["data"]
    cid = task["outstanding_call_id"]
    assert cid and task["error_code"] == "MODEL_RESULT_UNKNOWN"
    assert client.post(url + "/retry").json()["code"] == "MODEL_RESULT_UNKNOWN"
    assert client.post(url + "/retry", params=dict(reconciled_call_id=cid)).status_code == 200
    with Session(client.app.state.engine) as db, db.begin():
        event = db.scalars(select(AuthAuditLog).filter_by(action="zone_a_call_reconciled")).one()
        if legacy:
            event.project_id = event.target_id = None
            event.reason_code = f"{project_id}:{task['task_id']}:{cid}"
        else:
            assert (event.project_id, event.target_id, event.reason_code) == (
                project_id,
                task["task_id"],
                cid,
            )
        assert len(event.reason_code) <= 64
    gateway.mode = ""
    task = client.post(url + "/run").json()["data"]
    assert task["error_code"] == "MIGRATION_BUDGET_EXHAUSTED" and not task["outstanding_call_id"]
    monkeypatch.setitem(STAGE1_BEHAVIORAL_REVISION, "repair_planning_application", "changed")
    response = client.post(url + "/retry")
    assert response.status_code == 200, response.text
    fresh = response.json()["data"]
    assert fresh["task_id"] != task["task_id"] and fresh["stage"] == "queued"
    with Session(client.app.state.engine) as db:
        assert db.get(ZoneAMigrationCall, cid).state == "unknown"


@pytest.mark.parametrize(
    "failure",
    [
        "MIGRATION_BUDGET_EXHAUSTED",
        "MODEL_USAGE_OVERRUN",
        "BATCH_PLAN_CHANGED",
        "MODEL_WINDOW_EXCEEDED",
        "MIGRATION_MODEL_OUTPUT_LIMIT",
        "verify_warning",
        "legacy_inplace",
    ],
)
def test_historical_unknown_blocks_replan(env, monkeypatch, failure):
    client, _, gateway = env
    gateway.mode = "timeout"
    url = upload(client, "short")
    task = client.post(url + "/run").json()["data"]
    assert task["error_code"] == "MODEL_RESULT_UNKNOWN"
    with Session(client.app.state.engine) as db, db.begin():
        row = db.get(ZoneAMigrationTask, task["task_id"])
        assert db.get(ZoneAMigrationCall, row.outstanding_call_id).state == "unknown"
        row.outstanding_call_id = None
        if failure == "verify_warning":
            row.status = row.stage = failure
            row.error_code = None
        elif failure == "legacy_inplace":
            row.error_code = "INVALID_MENTION"
            row.failure_stage = "generate"
            row.completed_stages_json = "[]"
            row.generated_payload_json = None
            row.verification_payload_json = None
            batch = db.scalars(select(ZoneAMigrationBatch).filter_by(task_id=task["task_id"])).one()
            batch.stage = "generate_failed"
            batch.generated_json = None
            batch.verified_json = None
        else:
            row.error_code = failure
    monkeypatch.setitem(STAGE1_BEHAVIORAL_REVISION, "repair_planning_application", "changed")
    response = client.post(url + "/retry")
    assert response.status_code == 409, response.text
    assert response.json()["code"] == "MODEL_RESULT_UNKNOWN"


@pytest.mark.parametrize("stop", ["retry", "success", "split", "terminal"])
def test_correction_replay(env, monkeypatch, stop):
    seen = []
    if stop == "retry":
        env[1].stage1_max_repair_calls_per_piece = 10
        monkeypatch.setattr(migration, "_prediction_fits", lambda *args: True)

    def transform(stage, model, payload, answer):
        if stop == "retry" and stage.startswith("audit_w"):
            for vote in answer["verdicts"]:
                if vote["source_id"] == A and model == MODELS[1]:
                    vote.update(
                        verdict="FAIL_REPAIRABLE",
                        defects=[dict(code="CONDITION_OMISSION", obligation_id="o1")],
                    )
        if stop == "terminal" and stage.startswith("audit_w"):
            for vote in answer["verdicts"]:
                if vote["source_id"] == "p1_s4":
                    vote.update(verdict="PASS", defects=[])
        if stage == "repair":
            seen.append(payload)
            if not payload["execution"]["path"] and (
                len(seen) == 1 or stop in ("split", "terminal")
            ):
                answer["patches"][0]["target_ids"] = ["private_source"]

    with monkeypatch.context() as patch:
        if stop == "retry":
            stop_after_retry(patch)
        elif stop == "success":
            stop_before(patch, "audit_repair")
        else:
            fail = migration.Checkpoints._failure

            def interrupt(*args, **kwargs):
                fail(*args, **kwargs)
                from semantica_agent.modules.documents.checkpoints import Superseded

                raise Superseded

            patch.setattr(migration.Checkpoints, "_failure", interrupt)
        task, _ = mixed(env, "PASS", transform=transform)
    assert len(seen) == (1 if stop == "retry" else 2)
    task, audit = resume(env, task)
    assert audit is not None, task
    assert len(seen) == (4 if stop == "split" else 2)
    first, second = seen[:2]
    if stop == "retry":
        assert len(first["targets"]) == 3
    assert "correction" not in first
    assert second["correction"] == dict(
        version="repair-retry-v1",
        failure_code="patch_target_coverage",
        required_target_ids=sorted(t["id"] for t in first["targets"]),
        writable_aliases={
            t["id"]: {"writable_mentions": t["writable_mentions"]} for t in first["targets"]
        },
    )
    with Session(env[0].app.state.engine) as db:
        rows = db.scalars(
            select(ZoneAMigrationCall)
            .filter_by(task_id=task["task_id"], stage="repair")
            .order_by(ZoneAMigrationCall.created_at)
        ).all()
        a, b = [json.loads(r.response_json) for r in rows[:2]]
        assert a["kind"] == "validation_retry" and a["diagnostic"] == {
            "reason": "patch_target_coverage"
        }
        assert b["kind"] == ("success" if stop == "retry" else stop)
        assert a["_prior_retries"] == [] and b["_prior_retries"] == [
            [rows[0].call_id, "MODEL_RESPONSE_INVALID", a["_restriction_sha256"]]
        ]
        assert rows[0].request_sha256 != rows[1].request_sha256
        assert [r.request_sha256 for r in rows] == [
            sha256(body).hexdigest() for body in env[2].repair_bodies
        ]
        batch = db.scalars(select(ZoneAMigrationBatch).filter_by(task_id=task["task_id"])).one()
        assert {r.call_id for r in rows} <= json.loads(batch.verified_json)[
            "_restriction_ledger"
        ].keys()


def test_revision_changes_only_patch_digest(monkeypatch):
    def digest(protocol):
        return migration.plan_digest_v3(
            policy(), "parser", "content", "knowledge_only", [], repair_protocol=protocol
        )

    patch, legacy = "obligation-patch-v1", "replacement-v1"
    before, old = digest(patch), digest(legacy)
    monkeypatch.setitem(STAGE1_BEHAVIORAL_REVISION, "capacity_estimation", "changed")
    assert digest(patch) != before and digest(legacy) == old


@pytest.mark.parametrize("case", ["budget", "overrun", "unknown"])
def test_revision_replan(env, gateway, monkeypatch, case):
    client, settings, _ = env
    settings.stage1_max_model_calls_per_task = 1
    if case == "overrun":
        gateway.respond = lambda stage, **kw: error(stage, "MODEL_USAGE_OVERRUN")
    url = upload(client, "short")
    task = client.post(url + "/run").json()["data"]
    tid = task["task_id"]
    assert task["error_code"] == (
        "MODEL_USAGE_OVERRUN" if case == "overrun" else "MIGRATION_BUDGET_EXHAUSTED"
    )
    assert client.post(url + "/retry").status_code == 409
    calls = select(ZoneAMigrationCall).filter_by(task_id=tid)
    with Session(client.app.state.engine) as db, db.begin():
        row = db.scalars(calls).one()
        assert json.loads(row.response_json)["accounting"]["input_upper"] > 0
        saved = row.call_id, row.request_sha256, row.response_json
        if case == "unknown":
            row.state = "unknown"
    monkeypatch.setitem(STAGE1_BEHAVIORAL_REVISION, "repair_planning_application", "changed")
    response = client.post(url + "/retry")
    if case != "budget":
        assert response.status_code == 409 and response.json()["code"] == (
            "MODEL_RESULT_UNKNOWN" if case == "unknown" else "TASK_NOT_RETRYABLE"
        )
        return
    fresh = response.json()["data"]
    assert fresh["task_id"] != tid and fresh["stage"] == "queued"
    with Session(client.app.state.engine) as db:
        row = db.scalars(calls).one()
        assert saved == (row.call_id, row.request_sha256, row.response_json)
        assert db.get(ZoneAMigrationTask, tid).stale_ignored
        assert db.get(ZoneAMigrationTask, fresh["task_id"]).dedupe_key == "zone_a:review:" + tid
        assert db.scalars(
            select(AuthAuditLog).filter_by(
                action="zone_a_replan", target_id=fresh["task_id"], reason_code=tid
            )
        ).one()
