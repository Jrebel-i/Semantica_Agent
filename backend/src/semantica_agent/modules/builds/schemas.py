"""Public build history excludes all document, credential and index payloads."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from semantica_agent.core.envelope import PaginatedData


class BuildInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    mode: Literal["full", "incremental"]
    trigger_reason: str = Field(min_length=1, max_length=200)


class BuildItem(BaseModel):
    job_id: str
    mode: str
    trigger_reason: str
    status: str
    stage: str
    created_at: str
    graph_count: int
    graph_total: int
    chunk_count: int
    chunk_total: int
    a_version: str | None
    b_version: str | None
    c_commit: str | None
    release_id: str | None
    failure: str | None


class BuildPage(PaginatedData[BuildItem]):
    active_job_id: str | None
    current: BuildItem | None
