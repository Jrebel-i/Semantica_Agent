"""Public build history excludes all document, credential and index payloads."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from semantica_agent.core.envelope import PaginatedData


class BuildInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    mode: Literal["full", "incremental"]
    trigger_reason: str = Field(min_length=1, max_length=200)


class BuildItem(BaseModel):
    document_mode: Literal["bootstrap", "continuous", "frozen"] | None = None
    online_recall: bool | None = None
    storage_backend: Literal["postgresql"]
    integrity: Literal["verified", "pending", "failed"] | None = None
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
    reused_chunks: int
    a_version: str | None
    b_version: str | None
    c_commit: str | None
    release_id: str | None
    failure: str | None


class BuildPage(PaginatedData[BuildItem]):
    active_job_id: str | None
    current: BuildItem | None


class ReleaseSummary(BaseModel):
    document_mode: str = "bootstrap"
    online_recall: bool = True
    storage_backend: Literal["postgresql"]
    integrity: Literal["verified", "pending", "failed"] | None = None
    reused_chunks: int | None = None
    release_id: str
    a_version: str | None
    b_version: str | None
    c_commit: str
    mapping_sha256: str | None
    graph_version: str
    vector_version: str


class RollbackPreview(BaseModel):
    current: ReleaseSummary
    target: ReleaseSummary
    dependencies: list[str]
    pending: bool


class RollbackInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_release_id: str = Field(pattern=r"^[0-9a-f]{32}$")
