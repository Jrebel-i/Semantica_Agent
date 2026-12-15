"""A message producer must register the owned message before a user can edit SQL."""

from typing import Literal

from pydantic import BaseModel, ConfigDict
from sqlalchemy.orm.exc import StaleDataError

from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.iam.authz import require_permission

from .plans import QueryPlan, evaluate, require_active, stale, web_slot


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
    plan_summary: dict


def revalidate(state, actor, sid, mid, payload):
    factory = create_session_factory(state.engine)
    try:
        with factory.begin() as db:
            plan = db.get(QueryPlan, web_slot(sid, mid), with_for_update=True)
            if not plan or (plan.user_id, plan.chat_session, plan.message_id) != (
                actor.user.user_id,
                sid,
                mid,
            ):
                raise AppError(
                    status_code=404, code="QUERY_MESSAGE_NOT_FOUND", message="查询消息不存在"
                )
            require_permission(actor, "ask:chat", project_id=plan.project_id)
            require_active(db, plan)
            # Invalidate before any potentially slow index/proof reads, including failures.
            plan.validation = None
            plan.revision += 1
        result = evaluate(state, plan, payload.sql, payload.dialect)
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
            db.add(plan)
    except StaleDataError as exc:
        raise stale() from exc
    result["plan_summary"] = {k: v for k, v in plan.validation.items() if k != "sql"}
    return result
