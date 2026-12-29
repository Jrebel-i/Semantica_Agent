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


class BuildDiffEntry(BaseModel):
    table_ref: str
    diff_type: str
    risk: str
    reasons: list[str]
    evidence: list[str]
    paths: list[str]
    fields: list[str]


class BuildDiff(BaseModel):
    job_id: str
    base_release_id: str
    base_snapshot_id: str | None
    target_snapshot_id: str | None
    scope_hash: str | None
    c_commit: str
    a_snapshot: str
    rules_version: str
    policy_version: str
    generated_at: str
    gate: str
    counts: dict[str, int]
    entries: list[BuildDiffEntry]
    disabled: dict[str, list[str]]
    affected: list[str]
    unknown_lineage_tables: list[str] = Field(default_factory=list)
    impact_known: bool
    documents: list[str]
    next_cursor: int | None
    stale: bool


class ImpactReason(BaseModel):
    id: str
    ref: str
    definition_sha256: str
    cause_code: str
    trigger_evidence: str
    reason: str
    recovery_basis: str | None


class AssetImpact(BaseModel):
    ref: str
    status: Literal["hidden", "quarantine", "recovered"]
    causes: list[ImpactReason]


class RootCauseImpactGroup(BaseModel):
    cause_code: str
    label: str
    severity: str
    category: Literal["physical", "governance", "proof"]
    root_ref: str
    summary: str
    affected_count: int
    affected_refs: list[str]


class BuildPage(PaginatedData[BuildItem]):
    root_cause_count: int = 0
    root_cause_groups: list[RootCauseImpactGroup] = Field(default_factory=list)
    impacts_verified: bool = True
    impacts: list[AssetImpact] = Field(default_factory=list)
    active_job_id: str | None
    current: BuildItem | None
    report: BuildDiff | None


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
    disabled: list[str]
    pending: bool


class RollbackInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_release_id: str = Field(pattern=r"^[0-9a-f]{32}$")
