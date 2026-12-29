"""Project governance API. All writes recheck the actor under the project lock."""

from contextlib import contextmanager
from typing import Literal

from fastapi import APIRouter, Path, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from semantica_agent.core.envelope import ApiEnvelope
from semantica_agent.core.errors import AppError
from semantica_agent.core.request_context import reply
from semantica_agent.db.engine import create_session_factory, read_snapshot
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.usecases import _utc_now, lock_membership_writes
from semantica_agent.modules.projects.models import ProjectMember
from semantica_agent.modules.projects.pg_scope import (
    authorize_evolution_scope,
    evolution_read_scope,
)
from semantica_agent.modules.warehouse.publication import lock_project

from ..evolution_models import DomainAssignment, ProjectEvolutionPolicy
from ..feedback_router import authorized
from . import clustering
from . import verification as service

router = APIRouter(prefix="/api/v1/distillation/{project_id}", tags=["distillation"])


class PolicyInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    daily_llm_call_budget: int = Field(default=200, ge=0, le=1000000)
    auto_alignment_enabled: bool = False
    auto_alignment_actor_user_id: str | None = Field(default=None, min_length=1, max_length=64)
    auto_alignment_daily_cap: int = Field(default=10, ge=0, le=10000)
    allow_mcp_knowledge_contributions: bool = False
    allow_interaction_upload: bool = False


class PolicyData(PolicyInput):
    approval_mode: Literal["manual_all", "verified_migration"] = "manual_all"
    policy_version: int = 1
    updated_by_user_id: str | None = None
    updated_at: service.UtcTimestamp | None = None


class DomainInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    owner_user_id: str | None = Field(min_length=1, max_length=64)
    ontology_file_path: str | None = Field(
        default=None, max_length=255, pattern=r"^ontology/[\w-]+\.ontology\.yaml$"
    )
    description: str | None = Field(default=None, max_length=2000)


class DomainData(BaseModel):
    domain_key: str
    ontology_file_path: str
    owner_user_id: str | None
    description: str | None
    updated_by_user_id: str | None
    updated_at: service.UtcTimestamp


class Domains(BaseModel):
    items: list[DomainData]


@contextmanager
def _read(request, pid, *, assets=False):
    actor = authorized(request, pid)
    with (
        read_snapshot(request.app.state.engine) as db,
        evolution_read_scope(
            db, project_id=pid, actor_user_id=actor.user.user_id, permission="distill:manage"
        ),
    ):
        if assets:
            service.check_actor(db, pid, actor.user.user_id, assets=True)
        yield db


@contextmanager
def _write(request, pid):
    uid = authorized(request, pid).user.user_id
    with create_session_factory(request.app.state.engine).begin() as db:
        lock_membership_writes(db)
        lock_project(db, pid)
        authorize_evolution_scope(db, project_id=pid, actor_user_id=uid, action="write")
        yield db, uid


def _policy_data(request, row):
    # Old project switches are retained in storage for historical audits only.
    data = (
        {name: getattr(row, name) for name in PolicyData.model_fields if name != "approval_mode"}
        if row
        else {}
    )
    manual = request.app.state.settings.distillation_require_manual_approval
    return PolicyData(**data, approval_mode="manual_all" if manual else "verified_migration")


@router.get("/governance/policy")
def get_policy(request: Request, project_id: str) -> ApiEnvelope[PolicyData]:
    with _read(request, project_id) as db:
        row = db.get(ProjectEvolutionPolicy, project_id)
        return reply(request, _policy_data(request, row))


@router.put("/governance/policy")
def put_policy(request: Request, project_id: str, payload: PolicyInput) -> ApiEnvelope[PolicyData]:
    with _write(request, project_id) as (db, uid):
        row = db.get(
            ProjectEvolutionPolicy, project_id, with_for_update=True, populate_existing=True
        )
        if row is None:
            # GET exposes the default policy as version 1 before the first write.
            row = ProjectEvolutionPolicy(
                project_id=project_id,
                policy_version=PolicyData().policy_version,
                **payload.model_dump(),
            )
        else:
            for field, value in payload.model_dump(exclude_unset=True).items():
                setattr(row, field, value)
        row.policy_version += 1
        if row.auto_alignment_enabled and not row.auto_alignment_actor_user_id:
            raise AppError.invalid("AUTO_ALIGNMENT_ACTOR_REQUIRED", "启用自动对齐必须指定执行人")
        # Revocation must never prevent a maintainer from disabling auto-alignment
        # or independently disabling MCP knowledge contributions.
        disabling_mcp_only = (
            payload.model_fields_set
            <= {"allow_mcp_knowledge_contributions", "allow_interaction_upload"}
            and not payload.allow_interaction_upload
            and not payload.allow_mcp_knowledge_contributions
        )
        if not disabling_mcp_only and (
            row.auto_alignment_enabled or payload.auto_alignment_actor_user_id
        ):
            service.check_actor(db, project_id, row.auto_alignment_actor_user_id, assets=True)
        row.updated_by_user_id = uid
        row.updated_at = _utc_now()
        db.add(row)
        db.flush()
        result = _policy_data(request, row)
        service.audit(
            db, project_id, uid, "policy.update", project_id, result.model_dump(mode="json")
        )
        return reply(request, result)


@router.get("/governance/domains")
def domains(request: Request, project_id: str) -> ApiEnvelope[Domains]:
    with _read(request, project_id) as db:
        rows = db.scalars(
            select(DomainAssignment)
            .filter_by(project_id=project_id)
            .order_by(DomainAssignment.domain_key)
        )
        return reply(
            request,
            Domains(items=[DomainData.model_validate(row, from_attributes=True) for row in rows]),
        )


@router.put("/governance/domains/{domain_key}")
def assign_domain(
    request: Request,
    project_id: str,
    payload: DomainInput,
    domain_key: str = Path(max_length=128, pattern=r"^[\w-]+$"),
) -> ApiEnvelope[DomainData]:
    with _write(request, project_id) as (db, uid):
        if payload.owner_user_id is not None:
            service.check_actor(db, project_id, payload.owner_user_id)
            if not db.get(ProjectMember, (project_id, payload.owner_user_id)):
                raise AppError.invalid("DOMAIN_OWNER_INVALID", "负责人必须是项目成员")
        row = db.get(
            DomainAssignment, (project_id, domain_key), with_for_update=True, populate_existing=True
        )
        if not row:
            if payload.owner_user_id is None:
                raise AppError.not_found("DOMAIN_NOT_FOUND", "域不存在")
            row = DomainAssignment(
                project_id=project_id,
                domain_key=domain_key,
                ontology_file_path=f"ontology/{domain_key}.ontology.yaml",
            )
        if payload.ontology_file_path:
            row.ontology_file_path = payload.ontology_file_path
        if "description" in payload.model_fields_set:
            row.description = payload.description
        previous_owner = row.owner_user_id
        row.owner_user_id = payload.owner_user_id
        row.updated_by_user_id = uid
        row.updated_at = _utc_now()
        db.add(row)
        service.audit(
            db,
            project_id,
            uid,
            "domain.assign" if row.owner_user_id else "domain.unassign",
            domain_key,
            {
                "previous_owner_user_id": previous_owner,
                "owner_user_id": row.owner_user_id,
                "ontology_file_path": row.ontology_file_path,
            },
        )
        return reply(request, DomainData.model_validate(row, from_attributes=True))


@router.post("/cases/{case_id}/verify")
def verify(
    request: Request, project_id: str, case_id: str, payload: service.VerifyInput
) -> ApiEnvelope[service.Verification]:
    with _write(request, project_id) as (db, uid):
        clustering.sync_pending_mentions(db, project_id, uid)
        return reply(request, service.verify(db, project_id, case_id, uid, payload))


@router.get("/cases/{case_id}/verifications")
def history(request: Request, project_id: str, case_id: str) -> ApiEnvelope[service.History]:
    with _read(request, project_id) as db:
        return reply(request, service.history(db, project_id, case_id))


@router.get("/governance/funnel")
def funnel(
    request: Request, project_id: str, days: int = Query(30, ge=1, le=365)
) -> ApiEnvelope[service.Funnel]:
    with _read(request, project_id) as db:
        return reply(request, service.funnel(db, project_id, days))


@router.post("/governance/auto-alignment/trigger")
def trigger(
    request: Request, project_id: str, payload: service.Trigger | None = None
) -> ApiEnvelope[service.AlignmentJob]:
    actor = authorized(request, project_id)
    require_permission(actor, "knowledge:assets", project_id=project_id)
    with create_session_factory(request.app.state.engine).begin() as db:
        return reply(
            request,
            service.enqueue_auto_alignment(
                db,
                project_id=project_id,
                actor_user_id=actor.user.user_id,
                b_version=payload.b_version if payload else None,
            ),
        )


@router.get("/governance/auto-alignment")
def latest(request: Request, project_id: str) -> ApiEnvelope[service.AlignmentJob | None]:
    with _read(request, project_id, assets=True) as db:
        return reply(request, service.latest_job(db, project_id))
