"""Project-bound case previews, imports and reviewed revisions."""

from typing import Any

from fastapi import APIRouter, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field

from semantica_agent.core.envelope import ApiEnvelope, PaginatedData
from semantica_agent.core.errors import AppError
from semantica_agent.core.request_context import reply
from semantica_agent.db.engine import create_session_factory, scalar_page
from semantica_agent.modules.builds.usecases import current_id

from . import cases
from .cases import CaseItem, CaseRevision, Change, Status
from .gold import Gold
from .router import _list_snapshot, _uid
from .tickets import authorize


class EvalCasePage(PaginatedData[CaseItem]):
    current_release_id: str | None


class Batch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    preview: bool = Field(strict=True)
    items: list[Any] = Field(min_length=1, max_length=100)


class RowError(BaseModel):
    row: int
    message: str


class Report(BaseModel):
    items: list[CaseItem]
    errors: list[RowError]
    valid_count: int


class CaseRoute(APIRoute):
    def get_route_handler(self):
        original = super().get_route_handler()

        async def limited(request):
            if request.method in ("POST", "PUT"):
                sizes = request.headers.getlist("content-length")
                if (
                    len(sizes) != 1
                    or not sizes[0].isascii()
                    or not sizes[0].isdigit()
                    or len(sizes[0]) > 7
                    or int(sizes[0]) > 1048576
                    or "transfer-encoding" in request.headers
                ):
                    raise AppError(
                        status_code=413, code="CASE_SIZE", message="题库请求上限为 1 MiB"
                    )
            try:
                return await original(request)
            except RequestValidationError:
                raise cases.invalid() from None

        return limited


router = APIRouter(
    prefix="/api/v1/eval/{project_id}/cases", tags=["evaluation"], route_class=CaseRoute
)


@router.get("")
def list_cases(
    request: Request,
    project_id: str,
    page: int = Query(1, ge=1, le=1000000),
    page_size: int = Query(20, ge=1, le=100),
    keyword: str = Query("", max_length=160),
    status: Status | None = None,
) -> ApiEnvelope[EvalCasePage]:
    with _list_snapshot(request, project_id) as (db, _):
        query = cases.latest(project_id)
        if status:
            query = query.where(CaseRevision.status == status)
        if keyword.strip():
            query = query.where(
                CaseRevision.gold["question"].as_string().contains(keyword.strip(), autoescape=True)
                | CaseRevision.case_id.contains(keyword.strip(), autoescape=True)
            )
        query = query.order_by(CaseRevision.updated_at.desc(), CaseRevision.case_id)
        total, rows = scalar_page(db, query, (page - 1) * page_size, page_size)
        items = [CaseItem.model_validate(r) for r in rows]
        result = EvalCasePage.page_of(
            items, total, page, page_size, current_release_id=current_id(db, project_id)
        )
        return reply(request, result)


@router.post("")
def import_cases(request: Request, project_id: str, payload: Batch) -> ApiEnvelope[Report]:
    uid = _uid(request, project_id)
    with create_session_factory(request.app.state.engine).begin() as db:
        project, _ = authorize(db, uid, project_id, "eval:manage")
        valid = {}
        for i, raw in enumerate(payload.items, 1):
            try:
                valid[i] = Gold.model_validate(raw)
            except ValueError:
                continue
        documents = cases.project_documents(db, project_id, valid.values())
        for i, gold in list(valid.items()):
            try:
                gold.validate_scope(project.project_type, document_ids=documents)
            except ValueError:
                del valid[i]
        errors = [
            RowError(row=i, message="请检查题目、引用、金标与项目类型")
            for i in range(1, len(payload.items) + 1)
            if i not in valid
        ]
        rows = []
        if not payload.preview and not errors:
            rows = [
                CaseItem.model_validate(cases.create(db, project_id, uid, gold))
                for gold in valid.values()
            ]
        return reply(request, Report(items=rows, errors=errors, valid_count=len(valid)))


@router.put("/{case_id}")
def change_case(
    request: Request, project_id: str, case_id: str, payload: Change
) -> ApiEnvelope[CaseItem]:
    uid = _uid(request, project_id)
    with create_session_factory(request.app.state.engine).begin() as db:
        project, _ = authorize(db, uid, project_id, "eval:manage")
        row = cases.change(db, project, uid, case_id, payload)
        return reply(request, CaseItem.model_validate(row))
