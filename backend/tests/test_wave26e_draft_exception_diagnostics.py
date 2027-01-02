import logging
import sys
from pathlib import Path
from unittest.mock import MagicMock

from semantica_agent.modules.distillation import synthesis_draft as draft


def _materialize_failure(monkeypatch, build):
    run = draft.Run(
        run_id="run_x",
        project_id="p_x",
        source="migration",
        target="Alpha",
        version=1,
        frozen={"base_c_commit": "c0"},
    )
    monkeypatch.setattr(draft.NativePlan, "build", build)
    offending = []
    result = draft._materialize(MagicMock(), run, [run], True, offending, None, "u_x")
    assert result is None
    assert offending == [run]
    assert run.phase == "blocked"
    return run


def test_value_error_logs_only_innermost_location_and_keeps_public_blocker(monkeypatch, caplog):
    def inner():
        raise ValueError("secret_col_xyz")

    def fail_build(self):
        inner()

    monkeypatch.setattr(sys, "tracebacklimit", 1, raising=False)
    run = _materialize_failure(monkeypatch, fail_build)
    assert run.blocker_kind == "technical"
    assert run.blocker_code == "INVALID_CANDIDATE"
    assert run.blocker == "候选格式错误，需复核原文"
    assert run.blocker_details is None
    line = inner.__code__.co_firstlineno + 1
    assert caplog.record_tuples == [
        (
            draft.__name__,
            logging.WARNING,
            "NativePlan build failed with ValueError for run=run_x "
            f"at {Path(__file__).name}:{line} (inner)",
        )
    ]
    assert caplog.records[0].exc_info is None
    assert "secret_col_xyz" not in caplog.text


def test_missing_traceback_logs_unknown_location(monkeypatch, caplog):
    class NoTrace(ValueError):
        __traceback__ = property(lambda self: None, lambda self, value: None)

    def fail_build(self):
        raise NoTrace("secret_col_xyz")

    run = _materialize_failure(monkeypatch, fail_build)
    assert run.blocker_code == "INVALID_CANDIDATE"
    assert caplog.record_tuples == [
        (
            draft.__name__,
            logging.WARNING,
            "NativePlan build failed with NoTrace for run=run_x at unknown:0 (unknown)",
        )
    ]
    assert "secret_col_xyz" not in caplog.text


def test_plan_blocker_preserves_routing_without_technical_warning(monkeypatch, caplog):
    def block_build(self):
        raise draft.PlanBlocker("DEPENDENCY_BLOCKED", "message_x")

    run = _materialize_failure(monkeypatch, block_build)
    assert run.blocker_kind == "dependency"
    assert run.blocker_code == "DEPENDENCY_BLOCKED"
    assert run.blocker == "message_x"
    assert not any(
        r.name == draft.__name__ and r.levelno >= logging.WARNING for r in caplog.records
    )
