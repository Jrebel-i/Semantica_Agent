"""A message producer must register the owned message before a user can edit SQL."""

from typing import Literal

from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.orm.exc import StaleDataError

from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.chat.models import ChatEvent, ChatRun
from semantica_agent.modules.iam.authz import require_permission

from .confirmation_scope import preserves
from .plans import QueryPlan, evaluate, require_active, stale, web_slot
from .summary import PlanSummary


class EditSQL(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sql: str
    dialect: Literal["Doris", "Presto"]


class ValidationResult(BaseModel):
    valid: bool
    dialect: str
    checks: dict[str, dict]
    errors: list[str]
    normalized_sql: str
    plan_summary: PlanSummary


def revalidate(state, actor, sid, mid, payload, pid=None):
    factory = create_session_factory(state.engine)
    try:
        with factory.begin() as db:
            plan = db.get(QueryPlan, web_slot(sid, mid), with_for_update=True)
            if (
                not plan
                or sid.startswith("eval_")
                or (pid and pid != plan.project_id)
                or (plan.user_id, plan.chat_session, plan.message_id)
                != (
                    actor.user.user_id,
                    sid,
                    mid,
                )
            ):
                raise AppError(
                    status_code=404, code="QUERY_MESSAGE_NOT_FOUND", message="查询消息不存在"
                )
            require_permission(actor, "ask:chat", project_id=plan.project_id)
            require_active(db, plan)
            source = (
                select(ChatEvent.payload)
                .join(ChatRun)
                .where(
                    ChatRun.message_id == mid,
                    ChatRun.session_id == sid,
                    ChatRun.user_id == plan.user_id,
                    ChatRun.project_id == plan.project_id,
                    ChatRun.release_id == plan.release_id,
                    ChatRun.status == "completed",
                    ChatRun.is_evaluation.is_(False),
                    ChatEvent.event == "sql.validated",
                )
            )
            original = db.scalar(source)
            # Invalidate before any potentially slow index/proof reads, including failures.
            plan.validation = None
            plan.revision += 1
        if (
            not original
            or (original.get("plan_summary") or {}).get("selected_refs") != plan.selected_refs
        ):
            raise stale()
        result = evaluate(state, plan, payload.sql, payload.dialect)
        if result["valid"] and not preserves(
            original["sql"], original["dialect"], result["normalized_sql"], payload.dialect
        ):
            plan.validation = None
            result.update(valid=False, normalized_sql=None, errors=["请保留原问题的业务筛选条件"])
            result.pop("plan_summary", None)
            result["checks"]["catalog_schema"].update(passed=False, detail="业务筛选条件已变化")
        checks = result["checks"]
        checks["syntax"] = checks.pop("syntax_readonly")
        with factory.begin() as db:
            require_active(db, plan)
            if not plan.validation:
                raise AppError(
                    status_code=422,
                    code="SQL_VALIDATION_FAILED",
                    message="请核对查询检查结果",
                    data=result,
                )
            if db.scalar(source.with_for_update()) != original:
                raise stale()
            db.add(plan)
    except StaleDataError as exc:
        raise stale() from exc
    return result
