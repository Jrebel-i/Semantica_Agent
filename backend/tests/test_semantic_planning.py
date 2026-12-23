import subprocess
import sys

import pytest

from semantica_agent.request_budget import ModelBudget
from semantica_agent.semantic_audit.diagnostics import classify_validation_error
from semantica_agent.semantic_audit.planning import (
    MIN_CALIBRATION_SAMPLES,
    Capacity,
    CapacityExceeded,
    RequestNode,
    SourceInterval,
    bisect_codepoint_range,
    bisect_items,
    bisect_line_range,
    calibrate_profile,
    cold_calibration,
    default_reasoning_reserve,
    estimate_stage,
    node_digest,
    pack_units,
    prediction_fits,
    verify_subdivision_disjoint,
)


def test_planning_module_is_pure():
    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, semantica_agent.semantic_audit.planning as p; "
            "bad = ('sqlalchemy', 'semantica_agent.modules', 'semantica_agent.config', "
            "'semantica_agent.request_budget'); "
            "assert not any(m.startswith(bad) for m in sys.modules); "
            "assert p.MAX_SPLIT_DEPTH == 12 and p.MAX_TREE_NODES == 255",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert probe.returncode == 0, probe.stderr


def test_capacity_for_keeps_three_independent_dimensions_and_preserves_version():
    budget = ModelBudget(
        window=64_000,
        output=8_000,
        margin=500,
        synthesis_output=6_000,
        synthesis_response_bytes=32_768,
        audit_output=4_000,
        audit_response_bytes=16_384,
    )
    before = budget.version
    s1 = budget.capacity_for(
        stage_family="stage1_extract", wire_limit=65_536, disable_thinking=False
    )
    s2 = budget.capacity_for(
        stage_family="stage2_extract", wire_limit=65_536, disable_thinking=True
    )
    aud = budget.capacity_for(
        stage_family="stage2_audit", wire_limit=32_768, disable_thinking=False
    )
    assert budget.version == before
    assert s1 == Capacity(55_500, 8_000, 32_768, 65_536, 2_000)
    assert s2 == Capacity(40_000, 6_000, 32_768, 65_536, 0)
    assert aud == Capacity(40_000, 4_000, 16_384, 32_768, 1_000)


def test_deterministic_estimators_and_calibration():
    assert default_reasoning_reserve(8000, disable_thinking=False) == 2000
    assert default_reasoning_reserve(8000, disable_thinking=True) == 0
    pred = estimate_stage(
        "stage2_extract", sources=12, source_bytes=2000, mentions=12, reasoning_reserve=2000
    )
    assert pred.visible_tokens == 4297
    assert pred.content_bytes == 13635
    assert pred.wire_bytes == 2048 + 2 * pred.content_bytes + 4 * 2000
    assert prediction_fits(pred, Capacity(40_000, 8_000, 32_768, 65_536, 2_000))
    assert not prediction_fits(pred, Capacity(40_000, 5_000, 32_768, 65_536, 2_000))

    cold = calibrate_profile([], output_tokens=8000, disable_thinking=False)
    assert cold == cold_calibration(output_tokens=8000, disable_thinking=False)
    samples = [
        dict(
            predicted_visible_tokens=100,
            actual_visible_tokens=130 + (i % 5),
            predicted_content_bytes=200,
            actual_content_bytes=260,
            predicted_wire_bytes=500,
            actual_wire_bytes=600,
            reasoning_tokens=400 + i,
        )
        for i in range(MIN_CALIBRATION_SAMPLES)
    ]
    calibrated = calibrate_profile(samples, output_tokens=8000, disable_thinking=False)
    assert calibrated.version == "p90-v1" and calibrated.sample_count == MIN_CALIBRATION_SAMPLES
    assert calibrated.visible_multiplier_milli >= 1300
    assert calibrated.content_multiplier_milli == 1300
    assert calibrated.wire_multiplier_milli == 1200


def test_pack_units_allows_valid_singleton_exceeding_prediction():
    def build_group(group):
        if sum(group) > 10:
            raise CapacityExceeded("too large")
        return ("normal", tuple(group))

    def build_singleton(unit):
        return ("singleton", (unit,))

    packed = pack_units(
        [4, 4, 15, 3, 8],
        max_units=2,
        build_group=build_group,
        build_singleton=build_singleton,
    )
    assert packed == [
        ("normal", (4, 4)),
        ("singleton", (15,)),
        ("normal", (3,)),
        ("normal", (8,)),
    ]


def test_subdivision_and_node_digest_invariants():
    assert bisect_items(["a", "b", "c"]) == (("a",), ("b", "c"))
    assert bisect_items(["a"]) is None
    assert bisect_line_range(1, 5) == ((1, 3), (4, 5))
    assert bisect_line_range(3, 3) is None
    assert bisect_codepoint_range(0, 128) == ((0, 64), (64, 128))
    assert bisect_codepoint_range(0, 127) is None

    parent = SourceInterval("p1_s1", 1, 10)
    left = SourceInterval("p1_s1.L", 1, 5)
    right = SourceInterval("p1_s1.R", 6, 10)
    verify_subdivision_disjoint([parent], [left], [right])
    with pytest.raises(ValueError, match="INVALID_SUBDIVISION"):
        verify_subdivision_disjoint([parent], [left], [SourceInterval("p1_s1.R", 5, 10)])

    fp = SourceInterval("p1_s1", 1, 1, 0, 200)
    verify_subdivision_disjoint(
        [fp],
        [SourceInterval("p1_s1.L", 1, 1, 0, 100)],
        [SourceInterval("p1_s1.R", 1, 1, 100, 200)],
    )
    node_a = RequestNode("stage1_extract", "primary", "p1", "L", 0, (left,), "dep", 1)
    node_b = RequestNode("stage1_extract", "primary", "p1", "R", 0, (right,), "dep", 1)
    assert node_digest("plan1", node_a) != node_digest("plan1", node_b)
    assert node_digest("plan1", node_a) != node_digest("plan2", node_a)


def test_capacity_and_overrun_diagnostic_tags():
    class OutputCapacityError(ValueError):
        def __init__(self, reason):
            self.reason = reason
            super().__init__("MODEL_OUTPUT_CAPACITY")

    class DualModelCallError(RuntimeError):
        def __init__(self, code):
            self.code = code
            super().__init__(code)

    assert (
        classify_validation_error(OutputCapacityError("finish_length"))
        == "output_limit:finish_reason_length"
    )
    assert (
        classify_validation_error(OutputCapacityError("content_bytes"))
        == "output_limit:content_bytes"
    )
    assert classify_validation_error(OutputCapacityError("wire_bytes")) == "output_limit:wire_bytes"
    assert classify_validation_error(DualModelCallError("MODEL_USAGE_OVERRUN")) == "usage_overrun"
    assert (
        classify_validation_error(DualModelCallError("MIGRATION_BUDGET_EXHAUSTED"))
        == "budget_exhausted"
    )
