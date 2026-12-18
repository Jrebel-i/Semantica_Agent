from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

Backend = Literal["postgresql"]
Channel = Literal["exact", "lexical", "vector", "c_graph", "dim_values"]
Zone = Literal["A", "B", "C"]


class DebugSearch(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    query: str = Field(min_length=1, max_length=512)
    channels: list[Channel] = Field(min_length=1, max_length=5)
    top_k: int = Field(default=8, ge=1, le=20)
    rerank_enabled: bool = True
    zones: list[Zone] = Field(default=["C", "A", "B"], min_length=1, max_length=3)
    release_id: str | None = Field(default=None, pattern="^[0-9a-f]{32}$")
    evidence_ref: str | None = Field(default=None, min_length=1, max_length=1024)


class SearchHit(BaseModel):
    ref: str
    zone: Zone
    kind: str
    title: str
    snippet: str
    source: str
    source_path: str | None = None
    anchor: str | None = None
    start_line: int | None = None
    end_line: int | None = None
    paths: list[str]
    scores: dict[str, float]
    ranks: dict[str, int]
    rerank_score: float | None
    score: float
    supplemental: bool
    sql_eligible: bool
    reasons: list[str]
    evidence: str | None


class DebugResults(BaseModel):
    a_recall_enabled: bool
    storage_backend: Backend
    channels: list[str]
    release_id: str
    degraded: list[str]
    hits: list[SearchHit]
