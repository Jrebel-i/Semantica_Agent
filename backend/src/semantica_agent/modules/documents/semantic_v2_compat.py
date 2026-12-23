"""Unfinished historical runs require reconciliation and a new plan."""

from typing import NoReturn

from sqlalchemy import select

from .checkpoints import Checkpoints
from .migrator import DualModelCallError
from .models import ZoneAMigrationCall


def replay_v2(checkpoints: Checkpoints) -> NoReturn:
    with checkpoints.factory.begin() as session:
        task = checkpoints.lock(session)
        calls = select(ZoneAMigrationCall).filter_by(task_id=task.task_id)
        for call in session.scalars(calls):
            if call.state == "sent" or (
                call.state == "unknown" and task.outstanding_call_id == call.call_id
            ):
                error = DualModelCallError(
                    stage=call.stage, code="MODEL_RESULT_UNKNOWN", message="请先核对外部调用结果"
                )
                error.call_id = call.call_id
                raise error
        raise DualModelCallError(
            stage="plan", code="BATCH_PLAN_CHANGED", message="历史语义任务须重新规划为新版任务"
        )
