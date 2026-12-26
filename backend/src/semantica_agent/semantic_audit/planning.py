"""Pure capacity prediction, calibration, and deterministic subdivision planning."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from hashlib import sha256

from .quarantine import valid_coordinates
from .wire import canonical_bytes

PLANNER_VERSION = "adaptive-v1"
MAX_SPLIT_DEPTH = 12
MAX_TREE_NODES = 255
MAX_VALIDATION_ATTEMPTS_PER_NODE = 2
MAX_SEMANTIC_REPAIR_ROUNDS = 1
MIN_FRAGMENT_CODEPOINTS = 64
SAFETY_MULTIPLIER_MILLI = 1150
MIN_CALIBRATION_SAMPLES = 20
MAX_CALIBRATION_SAMPLES = 128

STAGE1_INITIAL_CEILINGS = {
    "piece": 16,
    "extract": 16,
    "inventory": 4,
    "audit": 3,
    "repair": 16,
}

STAGE2_INITIAL_CEILINGS = {
    "extract": 12,
    "inventory": 8,
    "audit": 6,
}


class CapacityExceeded(ValueError):
    """A candidate request group exceeds predicted or hard capacity."""


@dataclass(frozen=True)
class Capacity:
    input_bytes: int
    output_tokens: int
    content_bytes: int
    wire_bytes: int
    reasoning_tokens: int


@dataclass(frozen=True)
class Prediction:
    visible_tokens: int
    content_bytes: int
    wire_bytes: int


@dataclass(frozen=True)
class Calibration:
    visible_multiplier_milli: int = SAFETY_MULTIPLIER_MILLI
    content_multiplier_milli: int = SAFETY_MULTIPLIER_MILLI
    wire_multiplier_milli: int = 1000
    reasoning_reserve_tokens: int = 0
    sample_count: int = 0
    version: str = "cold-v1"

    def signature(self) -> dict[str, int | str]:
        return vars(self).copy()


@dataclass(frozen=True)
class SourceInterval:
    source_id: str
    start_line: int
    end_line: int
    start_offset: int | None = None
    end_offset: int | None = None

    def as_list(self) -> list[str | int | None]:
        return [
            self.source_id,
            self.start_line,
            self.end_line,
            self.start_offset,
            self.end_offset,
        ]


@dataclass(frozen=True)
class RequestNode:
    stage_family: str
    role: str
    root_id: str
    path: str
    repair_round: int
    owned: tuple[SourceInterval, ...]
    dependency_digest: str
    depth: int

    def execution_meta(self, plan_digest: str) -> dict[str, str | int]:
        return dict(
            node=node_digest(plan_digest, self),
            root=self.root_id,
            path=self.path,
            round=self.repair_round,
        )


def ceil_div(numerator: int, denominator: int) -> int:
    if denominator <= 0:
        raise ValueError("INVALID_DENOMINATOR")
    if numerator <= 0:
        return 0
    return (numerator + denominator - 1) // denominator


def default_reasoning_reserve(output_tokens: int, *, disable_thinking: bool) -> int:
    if disable_thinking or output_tokens <= 0:
        return 0
    return ceil_div(output_tokens, 4)


def cold_calibration(*, output_tokens: int, disable_thinking: bool) -> Calibration:
    return Calibration(
        reasoning_reserve_tokens=default_reasoning_reserve(
            output_tokens, disable_thinking=disable_thinking
        ),
    )


def _nearest_rank_p90(values: Sequence[int]) -> int:
    ordered = sorted(values)
    index = ceil_div(90 * len(ordered), 100) - 1
    return ordered[max(0, min(index, len(ordered) - 1))]


def calibrate_profile(
    samples: Sequence[dict[str, int]],
    *,
    output_tokens: int,
    disable_thinking: bool,
) -> Calibration:
    complete = [
        row
        for row in samples[-MAX_CALIBRATION_SAMPLES:]
        if all(
            type(row.get(key)) is int and row[key] >= 0
            for key in (
                "predicted_visible_tokens",
                "actual_visible_tokens",
                "predicted_content_bytes",
                "actual_content_bytes",
                "predicted_wire_bytes",
                "actual_wire_bytes",
                "reasoning_tokens",
            )
        )
        and row["predicted_visible_tokens"] > 0
        and row["predicted_content_bytes"] > 0
        and row["predicted_wire_bytes"] > 0
    ]
    if len(complete) < MIN_CALIBRATION_SAMPLES:
        return cold_calibration(output_tokens=output_tokens, disable_thinking=disable_thinking)

    def multiplier(metric):
        actual, predicted = f"actual_{metric}", f"predicted_{metric}"
        return _nearest_rank_p90(
            [max(1000, ceil_div(r[actual] * 1000, r[predicted])) for r in complete]
        )

    reasoning = (
        0 if disable_thinking else _nearest_rank_p90([r["reasoning_tokens"] for r in complete])
    )
    return Calibration(
        visible_multiplier_milli=multiplier("visible_tokens"),
        content_multiplier_milli=multiplier("content_bytes"),
        wire_multiplier_milli=multiplier("wire_bytes"),
        reasoning_reserve_tokens=reasoning,
        sample_count=len(complete),
        version="p90-v1",
    )


def estimate_stage(
    stage_family: str,
    *,
    sources: int,
    source_bytes: int = 0,
    mentions: int = 0,
    claims: int = 0,
    obligations: int = 0,
    defects: int = 0,
    dependency_count: int = 0,
    finding_density: int = 0,
    reasoning_reserve: int = 0,
    calibration: Calibration | None = None,
) -> Prediction:
    s = max(0, sources)
    b = max(0, source_bytes)
    m = max(0, mentions)
    c = max(0, claims)
    o = max(0, obligations)
    d = max(0, defects)
    dependencies = max(0, dependency_count)
    findings = max(0, finding_density)
    if stage_family == "stage1_extract":
        vis = 96 + 100 * s + ceil_div(b, 4)
        content = 256 + 260 * s + b
    elif stage_family in ("stage1_inventory", "stage2_inventory"):
        vis = 64 + 70 * s + ceil_div(b, 5)
        content = 192 + 180 * s + ceil_div(4 * b, 5)
    elif stage_family in ("stage1_audit", "stage2_audit"):
        vis = 64 + 50 * s + 24 * o + 12 * c
        content = 192 + 140 * s + 80 * o + 36 * c
    elif stage_family == "stage1_repair":
        vis = 96 + 100 * s + 80 * c + 36 * d + ceil_div(b, 6)
        content = 256 + 260 * s + 220 * c + 100 * d + b
    elif stage_family == "cross_piece_audit":
        vis = 96 + 32 * s + 18 * c + 24 * dependencies + 32 * findings
        content = 256 + 100 * s + 60 * c + 120 * dependencies + 160 * findings
    elif stage_family in ("stage2_extract", "stage2_repair"):
        repairs = d if stage_family == "stage2_repair" else 0
        vis = 96 + 120 * s + 150 * m + ceil_div(b, 5) + 36 * repairs
        content = 256 + 350 * s + 450 * m + b + 100 * repairs
    else:
        raise ValueError("UNKNOWN_STAGE_FAMILY")
    vis_milli = calibration.visible_multiplier_milli if calibration else SAFETY_MULTIPLIER_MILLI
    content_milli = calibration.content_multiplier_milli if calibration else SAFETY_MULTIPLIER_MILLI
    wire_milli = calibration.wire_multiplier_milli if calibration else 1000
    eff_reasoning = (
        calibration.reasoning_reserve_tokens
        if calibration and calibration.sample_count >= MIN_CALIBRATION_SAMPLES
        else max(0, reasoning_reserve)
    )
    scaled_vis = ceil_div(vis * vis_milli, 1000)
    scaled_content = ceil_div(content * content_milli, 1000)
    base_wire = 2048 + 2 * scaled_content + 4 * eff_reasoning
    scaled_wire = ceil_div(base_wire * wire_milli, 1000)
    return Prediction(
        visible_tokens=scaled_vis,
        content_bytes=scaled_content,
        wire_bytes=scaled_wire,
    )


def prediction_fits(
    prediction: Prediction,
    capacity: Capacity,
    *,
    calibration: Calibration | None = None,
) -> bool:
    reasoning = (
        calibration.reasoning_reserve_tokens
        if calibration and calibration.sample_count >= MIN_CALIBRATION_SAMPLES
        else capacity.reasoning_tokens
    )
    return (
        prediction.visible_tokens + reasoning <= capacity.output_tokens
        and prediction.content_bytes <= capacity.content_bytes
        and prediction.wire_bytes <= capacity.wire_bytes
    )


def pack_units[T, R](
    units: Sequence[T],
    *,
    max_units: int,
    build_group: Callable[[list[T]], R],
    build_singleton: Callable[[T], R] | None = None,
) -> list[R]:
    if max_units < 1:
        raise ValueError("INVALID_MAX_UNITS")
    packed: list[R] = []
    current: list[T] = []
    last: R  # Only the most recent successful expansion belongs in the result.
    for unit in units:
        if current:
            if len(current) < max_units:
                candidate = current + [unit]
                try:
                    built = build_group(candidate)
                except CapacityExceeded:
                    built = None
                if built is not None:
                    current, last = candidate, built
                    continue
            packed.append(last)
        current = [unit]
        try:
            last = build_group(current)
        except CapacityExceeded:
            if build_singleton is None:
                raise
            last = build_singleton(unit)
        assert last is not None
    if current:
        packed.append(last)
    return packed


def node_digest(plan_digest: str, node: RequestNode) -> str:
    payload = {
        "plan": plan_digest,
        "stage": node.stage_family,
        "role": node.role,
        "root": node.root_id,
        "path": node.path,
        "round": node.repair_round,
        "owned": [item.as_list() for item in node.owned],
        "dependencies": node.dependency_digest,
    }
    return sha256(canonical_bytes(payload)).hexdigest()


def bisect_items[T](items: Sequence[T]) -> tuple[tuple[T, ...], tuple[T, ...]] | None:
    if len(items) < 2:
        return None
    mid = len(items) // 2
    return tuple(items[:mid]), tuple(items[mid:])


def bisect_line_range(
    start_line: int, end_line: int
) -> tuple[tuple[int, int], tuple[int, int]] | None:
    if start_line >= end_line:
        return None
    mid = (start_line + end_line) // 2
    return (start_line, mid), (mid + 1, end_line)


def bisect_codepoint_range(
    start_offset: int,
    end_offset: int,
    *,
    min_codepoints: int = MIN_FRAGMENT_CODEPOINTS,
) -> tuple[tuple[int, int], tuple[int, int]] | None:
    if end_offset - start_offset < 2 * min_codepoints:
        return None
    mid = (start_offset + end_offset) // 2
    return (start_offset, mid), (mid, end_offset)


def verify_subdivision_disjoint(
    parent_owned: Sequence[SourceInterval],
    left_owned: Sequence[SourceInterval],
    right_owned: Sequence[SourceInterval],
) -> None:
    """Partition sources by ID, or split a single known line/offset range exactly."""
    if not parent_owned or not left_owned or not right_owned:
        raise ValueError("INVALID_SUBDIVISION")
    if any(
        not valid_coordinates(s.start_line, s.end_line, s.start_offset, s.end_offset)
        for group in (parent_owned, left_owned, right_owned)
        for s in group
    ):
        raise ValueError("INVALID_SUBDIVISION")
    if len(parent_owned) > 1:
        ids = {item.source_id for item in parent_owned}
        if len(ids) != len(parent_owned) or tuple(left_owned) + tuple(right_owned) != tuple(
            parent_owned
        ):
            raise ValueError("INVALID_SUBDIVISION")
        return
    (parent,) = parent_owned
    if len(left_owned) != 1 or len(right_owned) != 1:
        raise ValueError("INVALID_SUBDIVISION")
    (left,) = left_owned
    (right,) = right_owned
    intervals = (parent, left, right)
    if left.source_id == right.source_id:
        raise ValueError("INVALID_SUBDIVISION")
    if parent.start_line < parent.end_line:
        valid = (
            all(s.start_offset is None for s in intervals)
            and parent.start_line == left.start_line
            and left.end_line + 1 == right.start_line
            and right.end_line == parent.end_line
        )
    else:
        valid = (
            all(s.start_line == parent.start_line and s.start_offset is not None for s in intervals)
            and parent.start_offset == left.start_offset
            and left.end_offset == right.start_offset
            and right.end_offset == parent.end_offset
        )
    if not valid:
        raise ValueError("INVALID_SUBDIVISION")
