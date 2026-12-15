"""Public S06 mapping analysis and draft-preview contracts."""

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class MappingAsset(BaseModel):
    ref: str
    kind: str
    name: str
    file_path: str
    yaml_content: str
    payload: dict[str, Any] = Field(default_factory=dict)
    dataset: str | None = None
    field: str | None = None
    table_ref: str | None = None
    column: str | None = None
    columns: list[str] = Field(default_factory=list)
    status: str = "valid"
    sql_eligible: bool = False
    issues: list[str] = Field(default_factory=list)
    sources: list[str] = Field(default_factory=list)
    reverse_refs: list[str] = Field(default_factory=list)
    affected_metrics: list[str] = Field(default_factory=list)
    schema_core_hash: str | None = None
    join_proof: dict[str, Any] | None = None
    join_scope: dict[str, Any] | None = None


class MappingLedger(BaseModel):
    project_id: str
    commit_sha: str
    batch_id: str | None
    read_only: bool
    items: list[MappingAsset]
    impact_refs: list[str]


class MappingChange(BaseModel):
    model_config = ConfigDict(extra="forbid")

    batch_id: str = Field(min_length=1, max_length=64)
    commit_sha: str = Field(min_length=1, max_length=64)
    action: Literal["bind", "remap"]
    dataset: str = Field(min_length=1, max_length=128)
    field: str = Field(min_length=1, max_length=128)
    concept_ref: str | None = Field(default=None, max_length=192)
    role_alias: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]*$", max_length=128)
    filter_predicate: str | None = Field(default=None, max_length=1000)
    column: str | None = Field(default=None, max_length=128)
    composite_keys: list[str] | None = None


class MappingPreview(BaseModel):
    file_path: str
    base_commit: str
    yaml_content: str
    impact_refs: list[str]


def build_assets(
    docs: dict[str, dict[str, Any]], *, include_yaml: bool = True
) -> dict[str, MappingAsset]:
    """Index one fixed tree by stable ref, including individual logical fields."""
    from .lifecycle import effective_tree
    from .validator import render_canonical_yaml

    items = {}

    def add(path, kind, ref, obj, **context):
        if not isinstance(ref, str):
            return
        items[ref] = MappingAsset(
            ref=ref,
            kind=kind,
            name=obj.get("display_name") or obj.get("name") or ref,
            file_path=path,
            yaml_content=render_canonical_yaml(obj) if include_yaml else "",
            payload=obj,
            **context,
        )

    for path, doc in sorted(effective_tree(docs).items()):
        for scenario in doc.get("scenarios", []):
            add(path, "scenario", scenario["ref"], scenario)
        for rule in doc.get("rules", []):
            add(path, "rule", rule["ref"], rule)
        for segment in doc.get("segments", []):
            add(path, "segment", segment["ref"], segment, dataset=segment["dataset"])
        for concept in doc.get("concepts", []):
            add(path, "concept", concept.get("ref"), concept)
        for metric in doc.get("metrics", []):
            add(path, "metric", metric.get("ref"), metric, dataset=metric.get("dataset"))
        if doc.get("layer") != "mapping":
            continue
        add(path, "mapping", doc.get("ref"), doc)
        for ds in doc.get("datasets", []):
            name = ds["name"]
            table = ds["table_ref"]
            add(path, "dataset", f"dataset:{name}", ds, dataset=name, table_ref=table)
            for key, body in ds["fields"].items():
                add(
                    path,
                    "field",
                    f"field:{name}.{key}",
                    body,
                    dataset=name,
                    table_ref=table,
                    field=key,
                    column=body["column"],
                )
        for binding in doc.get("concept_mappings", []):
            add(
                path,
                "binding",
                binding["ref"],
                binding,
                dataset=binding["dataset"],
                field=binding["field"],
            )
        for join in doc.get("joins", []):
            add(path, "join", join["ref"], join)
    return items
