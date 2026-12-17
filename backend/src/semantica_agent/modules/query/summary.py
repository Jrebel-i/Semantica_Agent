"""The public confirmation contract is independent of the internal validation snapshot."""

from typing import Literal

from pydantic import BaseModel, ConfigDict


class PhysicalScope(BaseModel):
    model_config = ConfigDict(extra="forbid")
    table: str
    columns: list[str]


class PlanSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_type: Literal["business_metric", "physical_check"]
    target_refs: list[str]
    target_names: list[str]
    dependency_digest: str
    origin_digest: str
    physical_scope: PhysicalScope | list[PhysicalScope] | None
    version: str
    sha256: str
    dialect: Literal["Doris", "Presto"]
    release_id: str
    mapping_commit: str | None
    batch: str | None
    selected_refs: list[str]
    refs: list[str]
    preview_limit: Literal[20]
    expires_at: int
    time_filters: list[str]
    filters: list[str]
    row_limit: int | None
    tables: list[str]
    partitions: list[str]
    result_target: str


def public_summary(snapshot: dict) -> dict:
    fields = {k: snapshot[k] for k in PlanSummary.model_fields if k in snapshot}
    if isinstance(scope := fields.get("physical_scope"), dict):
        fields["physical_scope"] = {k: scope[k] for k in PhysicalScope.model_fields if k in scope}
    return PlanSummary.model_validate(fields).model_dump(mode="json")
